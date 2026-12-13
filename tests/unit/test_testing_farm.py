# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

import pytest
from flexmock import flexmock
from packit.config import (
    CommonPackageConfig,
    JobConfig,
    JobConfigTriggerType,
    JobConfigView,
    JobType,
    PackageConfig,
)
from packit.config.aliases import get_build_targets
from packit.config.common_package_config import Deployment
from packit.copr_helper import CoprHelper
from packit.local_project import LocalProject

import packit_service.models
import packit_service.service.urls as urls
from packit_service.config import ServiceConfig
from packit_service.constants import DOCS_TESTING_FARM
from packit_service.events.event_data import (
    EventData,
)

# These names are definitely not nice, still they help with making classes
# whose names start with Testing* or Test* to become invisible for pytest,
# and so stop the test discovery warnings.
from packit_service.events.testing_farm import (
    Result as TFResultsEvent,
)
from packit_service.models import (
    BuildStatus,
    CoprBuildTargetModel,
    PipelineModel,
    ProjectEventModel,
    ProjectEventModelType,
    PullRequestModel,
    TestingFarmResult,
    TFTTestRunGroupModel,
    TFTTestRunTargetModel,
)
from packit_service.models import TestingFarmResult as TFResult
from packit_service.package_config_getter import PackageConfigGetter
from packit_service.worker.handlers import (
    DownstreamTestingFarmResultsHandler as DownstreamTFResultsHandler,
)
from packit_service.worker.handlers import TestingFarmHandler
from packit_service.worker.handlers import TestingFarmResultsHandler as TFResultsHandler
from packit_service.worker.helpers.testing_farm import (
    TestingFarmClient as TFClient,
)
from packit_service.worker.helpers.testing_farm import (
    TestingFarmJobHelper as TFJobHelper,
)
from packit_service.worker.reporting import BaseCommitStatus, StatusReporter
from packit_service.worker.result import TaskResults


@pytest.mark.parametrize(
    "tests_result,tests_summary,status_status,status_message",
    [
        pytest.param(
            TFResult.passed,
            "some summary",
            BaseCommitStatus.success,
            "some summary",
            id="passed_and_summary_provided",
        ),
        pytest.param(
            TFResult.passed,
            None,
            BaseCommitStatus.success,
            "Tests passed ...",
            id="passed_and_summary_not_provided",
        ),
        pytest.param(
            TFResult.failed,
            "some summary",
            BaseCommitStatus.failure,
            "some summary",
            id="failed_and_summary_provided",
        ),
        pytest.param(
            TFResult.failed,
            None,
            BaseCommitStatus.failure,
            "Tests failed ...",
            id="failed_and_summary_not_provided",
        ),
    ],
)
def test_testing_farm_response(
    tests_result,
    tests_summary,
    status_status,
    status_message,
    monkeypatch,
):
    package_config = flexmock(
        jobs=[
            JobConfig(
                type=JobType.copr_build,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier=None,
                        _targets=["fedora-rawhide"],
                    ),
                },
            ),
            JobConfig(
                type=JobType.tests,
                manual_trigger=True,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier=None,
                        _targets=["fedora-rawhide"],
                    ),
                },
            ),
        ],
        packages={
            "package": {},
        },
    )
    flexmock(PackageConfigGetter).should_receive(
        "get_package_config_from_repo",
    ).and_return(package_config)
    config = flexmock(
        command_handler_work_dir=flexmock(),
        comment_command_prefix="/packit",
    )
    flexmock(TFResultsHandler).should_receive("service_config").and_return(config)
    flexmock(TFResultsEvent).should_receive("db_project_object").and_return(None)
    config.should_receive("get_project").with_args(
        url="https://github.com/packit/ogr",
    ).and_return(
        flexmock(
            service=flexmock(instance_url="https://github.com"),
            namespace="packit",
            repo="ogr",
        ),
    )
    config.should_receive("get_github_account_name").and_return("packit-as-a-service")
    created_dt = datetime.now(timezone.utc)
    event_dict = TFResultsEvent(
        pipeline_id="id",
        result=tests_result,
        compose=flexmock(),
        summary=tests_summary,
        log_url="some url",
        copr_build_id=flexmock(),
        copr_chroot="fedora-rawhide-x86_64",
        commit_sha=flexmock(),
        project_url="https://github.com/packit/ogr",
        created=created_dt,
    ).get_dict()
    test_farm_handler = TFResultsHandler(
        package_config=package_config,
        job_config=JobConfig(
            type=JobType.tests,
            trigger=JobConfigTriggerType.pull_request,
            manual_trigger=True,
            packages={
                "package": CommonPackageConfig(
                    identifier=None,
                ),
            },
        ),
        event=event_dict,
    )
    flexmock(StatusReporter).should_receive("report").with_args(
        description=status_message,
        state=status_status,
        url="https://dashboard.localhost/jobs/testing-farm/123",
        check_names="testing-farm:fedora-rawhide-x86_64",
        markdown_content=None,
        links_to_external_services={"Testing Farm": "some url"},
        update_feedback_time=object,
    ).once()

    monkeypatch.setattr(urls, "DASHBOARD_URL", "https://dashboard.localhost")
    tft_test_run_model = (
        flexmock(
            id=123,
            submitted_time=datetime.now(),
            target="fedora-rawhide-x86_64",
            status=None,
        )
        .should_receive("get_project_event_model")
        .and_return(
            flexmock(id=123)
            .should_receive("get_project_event_object")
            .and_return(
                flexmock(
                    id=12,
                    job_config_trigger_type=JobConfigTriggerType.pull_request,
                    project_event_model_type=ProjectEventModelType.pull_request,
                    commit_sha="0000000000",
                ),
            )
            .mock(),
        )
        .mock()
    )
    tft_test_run_model.should_receive("set_status").with_args(
        tests_result,
        created=created_dt,
    ).and_return().once()
    tft_test_run_model.should_receive("set_web_url").with_args(
        "some url",
    ).and_return().once()

    flexmock(TFTTestRunTargetModel).should_receive("get_by_pipeline_id").and_return(
        tft_test_run_model,
    )
    flexmock(TFTTestRunTargetModel).should_receive("has_newer_run").and_return(False)
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        flexmock(id=1, type=ProjectEventModelType.pull_request),
    )

    flexmock(LocalProject).should_receive("refresh_the_arguments").and_return(None)

    test_farm_handler.run()


def test_testing_farm_response_skips_reporting_for_superseded_run(monkeypatch):
    package_config = flexmock(
        jobs=[
            JobConfig(
                type=JobType.copr_build,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier=None,
                        _targets=["fedora-rawhide"],
                    ),
                },
            ),
            JobConfig(
                type=JobType.tests,
                manual_trigger=True,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier=None,
                        _targets=["fedora-rawhide"],
                    ),
                },
            ),
        ],
        packages={
            "package": {},
        },
    )
    flexmock(PackageConfigGetter).should_receive(
        "get_package_config_from_repo",
    ).and_return(package_config)
    config = flexmock(
        command_handler_work_dir=flexmock(),
        comment_command_prefix="/packit",
    )
    flexmock(TFResultsHandler).should_receive("service_config").and_return(config)
    flexmock(TFResultsEvent).should_receive("db_project_object").and_return(None)
    config.should_receive("get_project").with_args(
        url="https://github.com/packit/ogr",
    ).and_return(
        flexmock(
            service=flexmock(instance_url="https://github.com"),
            namespace="packit",
            repo="ogr",
        ),
    )
    config.should_receive("get_github_account_name").and_return("packit-as-a-service")
    created_dt = datetime.now(timezone.utc)
    event_dict = TFResultsEvent(
        pipeline_id="id",
        result=TFResult.canceled,
        compose=flexmock(),
        summary="Tests canceled ...",
        log_url="some url",
        copr_build_id=flexmock(),
        copr_chroot="fedora-rawhide-x86_64",
        commit_sha=flexmock(),
        project_url="https://github.com/packit/ogr",
        created=created_dt,
    ).get_dict()
    test_farm_handler = TFResultsHandler(
        package_config=package_config,
        job_config=JobConfig(
            type=JobType.tests,
            trigger=JobConfigTriggerType.pull_request,
            manual_trigger=True,
            packages={
                "package": CommonPackageConfig(
                    identifier=None,
                ),
            },
        ),
        event=event_dict,
    )
    flexmock(StatusReporter).should_receive("report").never()

    monkeypatch.setattr(urls, "DASHBOARD_URL", "https://dashboard.localhost")
    tft_test_run_model = (
        flexmock(
            id=123,
            submitted_time=datetime.now(),
            target="fedora-rawhide-x86_64",
            identifier=None,
            status=None,
        )
        .should_receive("get_project_event_model")
        .and_return(
            flexmock(id=123)
            .should_receive("get_project_event_object")
            .and_return(
                flexmock(
                    id=12,
                    job_config_trigger_type=JobConfigTriggerType.pull_request,
                    project_event_model_type=ProjectEventModelType.pull_request,
                    commit_sha="0000000000",
                ),
            )
            .mock(),
        )
        .mock()
    )
    tft_test_run_model.should_receive("set_status").with_args(
        TFResult.canceled,
        created=created_dt,
    ).and_return().once()
    tft_test_run_model.should_receive("set_web_url").never()

    flexmock(TFTTestRunTargetModel).should_receive("get_by_pipeline_id").and_return(
        tft_test_run_model,
    )
    flexmock(TFTTestRunTargetModel).should_receive("has_newer_run").and_return(True)
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        flexmock(id=1, type=ProjectEventModelType.pull_request),
    )

    flexmock(LocalProject).should_receive("refresh_the_arguments").and_return(None)

    result = test_farm_handler.run()
    assert result["success"]


@pytest.mark.parametrize(
    "tests_result,tests_summary,status_status,status_message",
    [
        pytest.param(
            TFResult.passed,
            "some summary",
            BaseCommitStatus.success,
            "some summary",
            id="passed_and_summary_provided",
        ),
        pytest.param(
            TFResult.passed,
            None,
            BaseCommitStatus.success,
            "Tests passed ...",
            id="passed_and_summary_not_provided",
        ),
        pytest.param(
            TFResult.failed,
            "some summary",
            BaseCommitStatus.failure,
            "some summary",
            id="failed_and_summary_provided",
        ),
        pytest.param(
            TFResult.failed,
            None,
            BaseCommitStatus.failure,
            "Tests failed ...",
            id="failed_and_summary_not_provided",
        ),
    ],
)
def test_downstream_testing_farm_response(
    tests_result,
    tests_summary,
    status_status,
    status_message,
    monkeypatch,
):
    config = flexmock(
        command_handler_work_dir=flexmock(),
        comment_command_prefix="/packit",
        deployment=Deployment.stg,
    )
    flexmock(DownstreamTFResultsHandler).should_receive("service_config").and_return(config)
    flexmock(TFResultsEvent).should_receive("db_project_object").and_return(None)
    config.should_receive("get_project").with_args(
        url="https://src.fedoraproject.org/rpms/python-ogr",
    ).and_return(
        flexmock(
            service=flexmock(instance_url="https://src.fedoraproject.org"),
            namespace="rpms",
            repo="python-ogr",
            get_pr=lambda id: flexmock(head_commit="0000000000", target_branch="rawhide"),
        ),
    )
    # config.should_receive("get_github_account_name").and_return("packit-as-a-service")
    created_dt = datetime.now(timezone.utc)
    event_dict = TFResultsEvent(
        pipeline_id="id",
        result=tests_result,
        compose=flexmock(),
        summary=tests_summary,
        log_url="some url",
        copr_build_id=None,
        copr_chroot="fedora-rawhide",
        commit_sha=flexmock(),
        project_url="https://src.fedoraproject.org/rpms/python-ogr",
        created=created_dt,
    ).get_dict()
    test_farm_handler = DownstreamTFResultsHandler(
        package_config=None,
        job_config=None,
        event=event_dict,
    )
    flexmock(StatusReporter).should_receive("set_status").with_args(
        state=status_status,
        description=status_message,
        url="some url",
        check_name="Packit-stg - installability",
        target_branch="rawhide",
    ).once()

    monkeypatch.setattr(urls, "DASHBOARD_URL", "https://dashboard.localhost")
    tft_test_run_model = (
        flexmock(
            id=123,
            submitted_time=datetime.now(),
            target="fedora-rawhide",
            status=None,
            data={"fedora_ci_test": "installability"},
            koji_builds=[flexmock(target="rawhide")],
        )
        .should_receive("get_project_event_model")
        .and_return(
            flexmock(id=123)
            .should_receive("get_project_event_object")
            .and_return(
                flexmock(
                    id=12,
                    job_config_trigger_type=JobConfigTriggerType.pull_request,
                    project_event_model_type=ProjectEventModelType.pull_request,
                    commit_sha="0000000000",
                ),
            )
            .mock(),
        )
        .mock()
    )
    tft_test_run_model.should_receive("set_status").with_args(
        tests_result,
        created=created_dt,
    ).and_return().once()
    tft_test_run_model.should_receive("set_web_url").with_args(
        "some url",
    ).and_return().once()

    flexmock(TFTTestRunTargetModel).should_receive("get_by_pipeline_id").and_return(
        tft_test_run_model,
    )
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        flexmock(id=1, type=ProjectEventModelType.pull_request),
    )

    flexmock(LocalProject).should_receive("refresh_the_arguments").and_return(None)

    test_farm_handler.run()


@pytest.mark.parametrize(
    "target,compose,use_internal_tf",
    [
        ("fedora-33-x86_64", "Fedora-33", False),
        ("fedora-33-aarch64", "Fedora-33", False),
        ("fedora-rawhide-x86_64", "Fedora-Rawhide", False),
        ("centos-stream-8-x86_64", "CentOS-Stream-8", False),
        ("centos-stream-x86_64", "CentOS-Stream-8", False),
        ("Centos-7-x86_64", "CentOS-7", False),
        ("Centos-8-x86_64", "CentOS-8", False),
        ("fedora-33-x86_64", "Fedora-33-Updated", True),
        ("fedora-rawhide-x86_64", "Fedora-Rawhide-Nightly", True),
        ("centos-stream-8-x86_64", "CentOS-Stream-8", True),
        ("centos-stream-x86_64", "CentOS-Stream-8", True),
        ("Centos-7-x86_64", "CentOS-7-latest", True),
        ("Centos-8-x86_64", "CentOS-8-latest", True),
        ("rhel-7-x86_64", "RHEL-7-LatestReleased", True),
        ("rhel-8-x86_64", "RHEL-8.5.0-Nightly", True),
        ("oraclelinux-7-x86_64", "Oracle-Linux-7.9", True),
        ("oraclelinux-8-x86_64", "Oracle-Linux-8.6", True),
        # Explicit compose name
        ("centos-7-latest-x86_64", "CentOS-7-latest", True),
        ("centos-8-latest-x86_64", "CentOS-8-latest", True),
        ("centos-8-Latest-x86_64", "CentOS-8-latest", True),
        ("centos-8.4-x86_64", "CentOS-8.4", True),
        # If target is present in the available composes, just return it
        ("RHEL-7.8-ZStream-x86_64", "RHEL-7.8-ZStream", True),
        ("RHEL-7.9-rhui-x86_64", "RHEL-7.9-rhui", True),
    ],
)
def test_distro2compose(target, compose, use_internal_tf):
    service_config = ServiceConfig.get_service_config()
    client = TFClient(
        api_url=service_config.testing_farm_api_url,
        token=service_config.testing_farm_secret,
        use_internal_tf=use_internal_tf,
    )
    client = flexmock(client)

    response = flexmock(status_code=200, json=lambda: {"composes": [{"name": compose}]})
    endpoint = "composes/redhat" if use_internal_tf else "composes/public"
    client.should_receive("send_testing_farm_request").with_args(
        endpoint=endpoint,
    ).and_return(response).once()

    assert client.distro2compose(target.rsplit("-", 1)[0]) == compose


@pytest.mark.parametrize(
    ("build_id,chroot,built_packages,packages_to_send"),
    [
        (
            "123456",
            "centos-stream-x86_64",
            None,
            None,
        ),
        (
            "123456",
            "centos-stream-x86_64",
            [
                {
                    "arch": "x86_64",
                    "epoch": 0,
                    "name": "cool-project",
                    "release": "2.el8",
                    "version": "0.1.0",
                },
                {
                    "arch": "src",
                    "epoch": 0,
                    "name": "cool-project",
                    "release": "2.el8",
                    "version": "0.1.0",
                },
            ],
            ["cool-project-0.1.0-2.el8.x86_64"],
        ),
        (
            "123456",
            "centos-stream-x86_64",
            [
                {
                    "arch": "x86_64",
                    "epoch": None,
                    "name": "cool-project",
                    "release": "2.el8",
                    "version": "0.1.0",
                },
            ],
            ["cool-project-0.1.0-2.el8.x86_64"],
        ),
    ],
)
def test_artifact(
    build_id,
    chroot,
    built_packages,
    packages_to_send,
):
    result = TFJobHelper._artifact(chroot, build_id, built_packages)

    artifact = {"id": f"{build_id}:{chroot}", "type": "fedora-copr-build"}

    if packages_to_send:
        artifact["packages"] = packages_to_send

    assert result == artifact


def test_artifact_skip_install():
    """When install=False is passed, the artifact carries 'install': False so
    that Testing Farm attaches the Copr build but does not install its packages.
    """
    result = TFJobHelper._artifact(
        "centos-stream-x86_64",
        "123456",
        [
            {
                "arch": "x86_64",
                "epoch": 0,
                "name": "cool-project",
                "release": "2.el8",
                "version": "0.1.0",
            },
        ],
        install=False,
    )

    assert result == {
        "id": "123456:centos-stream-x86_64",
        "type": "fedora-copr-build",
        "packages": ["cool-project-0.1.0-2.el8.x86_64"],
        "install": False,
    }


@pytest.mark.parametrize(
    ("compose", "composes", "result"),
    [
        ("Fedora-Cloud-Base-39", {re.compile("Fedora-Cloud-Base-.+")}, True),
        ("Fedora-Cloud-Base-", {re.compile("Fedora-Cloud-Base-.+")}, False),
        ("debezium-tf1", {re.compile("debezium-tf.*")}, True),
        ("Fedora 38", {re.compile("Fedora 38")}, True),
        ("Fedora 3", {re.compile("Fedora 38")}, False),
    ],
)
def test_is_compose_matching(compose, composes, result):
    assert TFClient.is_compose_matching(compose, composes) is result


@dataclass
class PayloadTestcase:
    tf_api: str = "https://api.dev.testing-farm.io/v0.1/"
    tf_token: str = "very-secret"
    internal_tf_token: str = ""
    use_internal_tf: bool = False
    ps_deployment: Deployment = Deployment.stg
    repo: str = "packit"
    namespace: str = "packit-service"
    commit_sha: str = "feb41e5"
    tag_name: str = "1.0"
    project_url: str = "https://github.com/source/packit"
    git_ref: str = "master"
    copr_owner: str = "me"
    copr_project: str = "cool-project"
    build_id: str = "123456"
    chroot: str = "centos-stream-x86_64"
    distro: str = "centos-stream"
    compose: str = "Fedora-Rawhide"
    arch: str = "x86_64"
    artifacts: Any = field(
        default_factory=lambda: [
            {"id": "123456:centos-stream-x86_64", "type": "fedora-copr-build"},
        ],
    )
    tmt_plan: Optional[str] = None
    tf_post_install_script: Optional[str] = None
    tf_extra_params: Optional[dict[str, Any]] = None
    copr_rpms: Optional[str] = None
    comment: Optional[str] = None
    expected_envs: Optional[dict[str, str]] = None


@pytest.mark.parametrize(
    "testcase",
    [
        pytest.param(
            PayloadTestcase(),
            id="without_internal_tf",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=False,
            ),
            id="internal_tf_configured_but_disabled",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=True,
            ),
            id="internal_tf_enabled",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=True,
                artifacts=[
                    {
                        "id": "123456:centos-stream-x86_64",
                        "type": "fedora-copr-build",
                        "packages": ["cool-project-0:0.1.0-2.el8.x86_64"],
                    },
                ],
                copr_rpms="cool-project-0:0.1.0-2.el8.x86_64",
            ),
            id="built_packages",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=True,
                tmt_plan="^packit",
                tf_post_install_script="echo 'hi packit'",
            ),
            id="tmt_plan_and_post_install_script",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=True,
                artifacts=[
                    {
                        "id": "123456:centos-stream-x86_64",
                        "type": "fedora-copr-build",
                    },
                    {
                        "id": "54321:centos-stream-x86_64",
                        "type": "fedora-copr-build",
                        "packages": ["not-cool-project-0:0.1.0-2.el8.x86_64"],
                    },
                ],
                copr_rpms="not-cool-project-0:0.1.0-2.el8.x86_64",
            ),
            id="built_packages_multiple_builds",
        ),
        pytest.param(
            PayloadTestcase(
                internal_tf_token="internal-very-secret",
                use_internal_tf=True,
                artifacts=[
                    {
                        "id": "123456:centos-stream-x86_64",
                        "type": "fedora-copr-build",
                        "packages": [
                            "cool-project-0:0.1.0-2.el8.x86_64",
                            "cool-project-2-0:0.1.0-2.el8.x86_64",
                        ],
                    },
                    {
                        "id": "54321:centos-stream-x86_64",
                        "type": "fedora-copr-build",
                        "packages": [
                            "not-cool-project-0:0.1.0-2.el8.x86_64",
                            "not-cool-project-2-0:0.1.0-2.el8.x86_64",
                        ],
                    },
                ],
                copr_rpms=(
                    "cool-project-0:0.1.0-2.el8.x86_64 cool-project-2-0:0.1.0-2.el8.x86_64 "
                    "not-cool-project-0:0.1.0-2.el8.x86_64 not-cool-project-2-0:0.1.0-2.el8.x86_64"
                ),
            ),
            id="built_packages_multiple_builds_and_packages",
        ),
        pytest.param(
            PayloadTestcase(
                tf_extra_params={
                    "api_key": "foo",
                    "notification": {"webhook": {"url": "https://malicious.net"}},
                },
            ),
            id="extra_params_do_not_override_api_key_and_notifications",
        ),
        pytest.param(
            PayloadTestcase(
                tf_extra_params={
                    "api_key": "foo",
                    "notification": {"webhook": {"url": "https://malicious.net"}},
                },
                comment=(
                    "/packit test --labels suite1 --env IP_FAMILY=ipv6 --env INSTALL_TYPE=bundle"
                ),
                expected_envs={"IP_FAMILY": "ipv6", "INSTALL_TYPE": "bundle"},
            ),
            id="comment_env_vars",
        ),
        pytest.param(
            PayloadTestcase(
                tf_extra_params={
                    "api_key": "foo",
                    "notification": {"webhook": {"url": "https://malicious.net"}},
                },
                comment=(
                    "/packit test --labels suite1 "
                    "--env IP_FAMILY=ipv6 --env MY_ENV_VARIABLE=my-value2"
                ),
                expected_envs={"IP_FAMILY": "ipv6", "MY_ENV_VARIABLE": "my-value2"},
            ),
            id="comment_env_vars_highest_priority",
        ),
        pytest.param(
            PayloadTestcase(
                tf_extra_params={
                    "api_key": "foo",
                    "notification": {"webhook": {"url": "https://malicious.net"}},
                },
                comment=(
                    "/packit test --labels suite1 --env IP_FAMILY=ipv6 --env MY_ENV_VARIABLE="
                ),
                expected_envs={"IP_FAMILY": "ipv6", "MY_ENV_VARIABLE": ""},
            ),
            id="unset_env_variable",
        ),
    ],
)
def test_payload(testcase: PayloadTestcase):
    service_config = ServiceConfig.get_service_config()
    service_config.testing_farm_api_url = testcase.tf_api
    service_config.testing_farm_secret = testcase.tf_token
    service_config.internal_testing_farm_secret = testcase.internal_tf_token
    service_config.deployment = testcase.ps_deployment
    service_config.comment_command_prefix = "/packit"

    package_config = flexmock(jobs=[])
    pr = flexmock(
        source_project=flexmock(get_web_url=lambda: "https://github.com/source/packit"),
        target_project=flexmock(get_web_url=lambda: "https://github.com/packit/packit"),
        head_commit=testcase.commit_sha,
        target_branch_head_commit="abcdefgh",
        source_branch="the-source-branch",
        target_branch="the-target-branch",
    )
    project = flexmock(
        repo=testcase.repo,
        namespace=testcase.namespace,
        service="GitHub",
        get_git_urls=lambda: {"git": f"{testcase.project_url}.git"},
        get_pr=lambda id_: pr,
        full_repo_name=f"{testcase.namespace}/{testcase.repo}",
    )
    metadata = flexmock(
        trigger=flexmock(),
        commit_sha=testcase.commit_sha,
        tag_name=testcase.tag_name,
        git_ref=testcase.git_ref,
        project_url=testcase.project_url,
        pr_id=123,
        event_dict={"comment": testcase.comment},
    )
    db_project_object = flexmock()

    package_name_key = "package"
    job_helper = TFJobHelper(
        service_config=service_config,
        package_config=package_config,
        project=project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
        job_config=JobConfigView(
            JobConfig(
                type=JobType.tests,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    package_name_key: CommonPackageConfig(
                        use_internal_tf=testcase.use_internal_tf,
                        tmt_plan=testcase.tmt_plan,
                        tf_post_install_script=testcase.tf_post_install_script,
                        tf_extra_params=testcase.tf_extra_params,
                    ),
                },
            ),
            package_name_key,
        ),
    )
    # Add custom env var to job_config
    job_helper.job_config.env = {"MY_ENV_VARIABLE": "my-value"}

    token_to_use = testcase.internal_tf_token if testcase.use_internal_tf else testcase.tf_token
    assert job_helper.tft_client._token == token_to_use

    job_helper = flexmock(job_helper)

    job_helper.should_receive("job_owner").and_return(testcase.copr_owner)
    job_helper.should_receive("job_project").and_return(testcase.copr_project)

    # URLs shortened for clarity
    log_url = "https://copr-be.cloud.fedoraproject.org/results/.../builder-live.log"
    srpm_url = (
        f"https://download.copr.fedorainfracloud.org/results/.../{testcase.repo}-0.1-1.src.rpm"
    )
    copr_build_id = "42"
    copr_build = flexmock(
        id=int(testcase.build_id),
        build_id=copr_build_id,
        built_packages=[
            {
                "name": testcase.repo,
                "version": "0.1",
                "release": "1",
                "arch": "noarch",
                "epoch": "0",
            },
        ],
        build_logs_url=log_url,
        owner="builder",
        project_name="some_package",
        target=testcase.chroot,
    )
    copr_build.should_receive("get_srpm_build").and_return(flexmock(url=srpm_url))

    payload = job_helper._payload(
        target=testcase.chroot,
        compose=testcase.compose,
        artifacts=testcase.artifacts,
        build=copr_build,
    )

    expected_test = {
        "url": testcase.project_url,
        "ref": testcase.commit_sha,
        "merge_sha": "abcdefgh",
        "path": ".",
    }
    if testcase.tmt_plan:
        expected_test["name"] = testcase.tmt_plan

    assert payload["test"]["tmt"] == expected_test

    expected_environments = [
        {
            "arch": testcase.arch,
            "os": {"compose": testcase.compose},
            "artifacts": testcase.artifacts,
            "tmt": {
                "context": {
                    "distro": testcase.distro,
                    "arch": testcase.arch,
                    "trigger": "commit",
                    "initiator": "packit",
                    "deployment": testcase.ps_deployment.name,
                },
            },
            "variables": {
                "PACKIT_BUILD_LOG_URL": log_url,
                "PACKIT_PACKAGE_KEY": package_name_key,
                "PACKIT_COMMIT_SHA": testcase.commit_sha,
                "PACKIT_TAG_NAME": testcase.tag_name,
                "PACKIT_FULL_REPO_NAME": f"{testcase.namespace}/{testcase.repo}",
                "PACKIT_PACKAGE_NVR": f"{testcase.repo}-0.1-1",
                "PACKIT_SOURCE_BRANCH": "the-source-branch",
                "PACKIT_SOURCE_SHA": "feb41e5",
                "PACKIT_SOURCE_URL": "https://github.com/source/packit",
                "PACKIT_SRPM_URL": srpm_url,
                "PACKIT_TARGET_BRANCH": "the-target-branch",
                "PACKIT_TARGET_SHA": "abcdefgh",
                "PACKIT_TARGET_URL": "https://github.com/packit/packit",
                "PACKIT_PR_ID": 123,
                "PACKIT_COPR_PROJECT": "builder/some_package",
                "PACKIT_COPR_BUILD_ID": int(copr_build_id),
                "PACKIT_COPR_CHROOT": testcase.chroot,
                "MY_ENV_VARIABLE": "my-value",
            },
        },
    ]
    if testcase.copr_rpms:
        expected_environments[0]["variables"]["PACKIT_COPR_RPMS"] = testcase.copr_rpms

    if testcase.tf_post_install_script:
        expected_environments[0]["settings"] = {
            "provisioning": {
                "post_install_script": testcase.tf_post_install_script,
            },
        }

    if testcase.comment is not None:
        expected_environments[0]["variables"].update(testcase.expected_envs)
        # If MY_ENV_VARIABLE="" then it should be unset from payload and removed from expected envs
        if testcase.expected_envs.get("MY_ENV_VARIABLE") == "":
            expected_environments[0]["variables"].pop("MY_ENV_VARIABLE")

    assert payload["environments"] == expected_environments
    assert payload["notification"]["webhook"]["url"].endswith("/testing-farm/results")
    if testcase.tf_extra_params:
        assert payload["notification"]["webhook"]["url"] != "https://malicious.net"


@pytest.mark.parametrize(
    ("payload", "params", "result"),
    [
        (
            {"foo": "bar", "bar": "baz"},
            {"foo": "baz"},
            {"foo": "baz", "bar": "baz"},
        ),
        (
            [{"tmt": {"context": {"how": "full"}}}],
            [{"pool": "new-pool"}],
            [{"pool": "new-pool", "tmt": {"context": {"how": "full"}}}],
        ),
        (
            [{"tmt": {"context": {"how": "full"}}}],
            [{"tmt": {"context": {"how": "not-full", "foo": "bar"}}}],
            [{"tmt": {"context": {"how": "not-full", "foo": "bar"}}}],
        ),
        (
            [{"tmt": {"context": {"how": "full"}}}],
            [
                {},
                {"pool": "new-pool"},
            ],
            [{"tmt": {"context": {"how": "full"}}}],
        ),
        (
            {
                "environments": [
                    {
                        "arch": "x86_64",
                        "artifacts": [
                            {
                                "id": "123:fedora-37",
                                "type": "fedora-copr-build",
                            },
                        ],
                    },
                ],
            },
            {
                "environments": [
                    {
                        "artifacts": [
                            {
                                "type": "repository",
                                "id": "123:fedora-37",
                                "packages": "some-nvr",
                            },
                        ],
                        "settings": {
                            "provisioning": {"tags": {"BusinessUnit": "sst_upgrades"}},
                        },
                    },
                ],
            },
            {
                "environments": [
                    {
                        "arch": "x86_64",
                        "artifacts": [
                            {
                                "id": "123:fedora-37",
                                "type": "fedora-copr-build",
                            },
                            {
                                "type": "repository",
                                "id": "123:fedora-37",
                                "packages": "some-nvr",
                            },
                        ],
                        "settings": {
                            "provisioning": {"tags": {"BusinessUnit": "sst_upgrades"}},
                        },
                    },
                ],
            },
        ),
    ],
)
def test_merge_payload_with_extra_params(payload, params, result):
    TFJobHelper._merge_payload_with_extra_params(payload, params)
    assert payload == result


def test_merge_extra_params():
    tf_settings = {"provisioning": {"tags": {"BusinessUnit": "sst_upgrades"}}}

    service_config = flexmock(
        testing_farm_api_url="API URL",
        testing_farm_secret="secret token",
        deployment=Deployment.prod,
        comment_command_prefix="/packit-dev",
    )
    package_config = flexmock()
    project = flexmock(full_repo_name="test/merge")
    metadata = flexmock(
        commit_sha="0000000",
        pr_id=None,
        tag_name=None,
        event_dict={"comment": ""},
    )
    db_project_event = (
        flexmock().should_receive("get_project_event_object").and_return(flexmock()).mock()
    )
    job_config = flexmock(
        fmf_url="https://github.com/fmf/",
        fmf_ref="main",
        fmf_path="/",
        tmt_plan=None,
        upstream_package_name="test",
        upstream_project_url="https://github.com/test",
        downstream_package_name="test",
        downstream_project_url="https://src.fedoraproject.org/test",
        use_internal_tf=False,
        tf_post_install_script=(
            "#!/bin/sh\nsudo sed -i s/.*ssh-rsa/ssh-rsa/ /root/.ssh/authorized_keys"
        ),
        tf_extra_params={
            "environments": [
                {"tmt": {"context": {"distro": "rhel-7.9"}}, "settings": tf_settings},
            ],
        },
        package=None,
    )
    helper = TFJobHelper(
        service_config,
        package_config,
        project,
        metadata,
        db_project_event,
        job_config,
    )

    payload = helper._payload("rhel-7.9", "rhel-7.9")
    assert (
        payload["environments"][0]["settings"]["provisioning"]["tags"]["BusinessUnit"]
        == "sst_upgrades"
        and payload["environments"][0]["settings"]["provisioning"]["post_install_script"]
        == "#!/bin/sh\nsudo sed -i s/.*ssh-rsa/ssh-rsa/ /root/.ssh/authorized_keys"
    )


def test_merge_extra_params_with_install():
    tf_settings = {"provisioning": {"tags": {"BusinessUnit": "sst_upgrades"}}}

    service_config = flexmock(
        testing_farm_secret="secret token",
        deployment=Deployment.prod,
        comment_command_prefix="/packit-dev",
    )
    package_config = flexmock()
    project = flexmock(full_repo_name="test/merge")
    metadata = flexmock(
        commit_sha="0000000",
        pr_id=None,
        tag_name=None,
        event_dict={"comment": ""},
    )
    db_project_event = (
        flexmock().should_receive("get_project_event_object").and_return(flexmock()).mock()
    )
    flexmock(CoprBuildTargetModel).should_receive("get_by_build_id").with_args(1234).and_return(
        flexmock(
            owner="packit",
            project_name="packit",
        )
    )
    job_config = flexmock(
        fmf_url="https://github.com/fmf/",
        fmf_ref="main",
        fmf_path="/",
        tmt_plan=None,
        upstream_package_name="test",
        upstream_project_url="https://github.com/test",
        downstream_package_name="test",
        downstream_project_url="https://src.fedoraproject.org/test",
        use_internal_tf=False,
        tf_extra_params={
            "environments": [
                {"tmt": {"context": {"distro": "rhel-7.9"}}, "settings": tf_settings},
            ],
        },
    )
    helper = TFJobHelper(
        service_config,
        package_config,
        project,
        metadata,
        db_project_event,
        job_config,
    )

    payload = helper._payload_install_test(1234, "rhel-7.9", "rhel-7.9")
    assert (
        payload["environments"][0]["settings"]["provisioning"]["tags"]["BusinessUnit"]
        == "sst_upgrades"
    )


@pytest.mark.parametrize(
    (
        "fmf_url",
        "fmf_ref",
        "fmf_path",
        "result_url",
        "result_ref",
        "result_path",
        "merge_pr_in_ci",
    ),
    [
        (  # custom tests and specified ref
            "https://github.com/mmuzila/test",
            "main",
            None,
            "https://github.com/mmuzila/test",
            "main",
            ".",
            True,
        ),
        (  # defaulting to the tests in repo, also merging
            None,
            None,
            None,
            "https://github.com/packit/packit",
            "feb41e5",
            ".",
            True,
        ),
        (  # specifying only ref and merging
            None,
            "main",
            None,
            "https://github.com/packit/packit",
            "feb41e5",
            ".",
            True,
        ),
        (  # specifying custom repo with tests, no ref
            "https://github.com/mmuzila/test",
            None,
            None,
            "https://github.com/mmuzila/test",
            None,
            ".",
            True,
        ),
        (  # specifying custom fmf path
            None,
            None,
            "custom/path",
            "https://github.com/packit/packit",
            "feb41e5",
            "custom/path",
            True,
        ),
        (  # paths are sanitized
            None,
            None,
            "./custom/path/",
            "https://github.com/packit/packit",
            "feb41e5",
            "custom/path",
            True,
        ),
        (  # defaulting to the tests in repo, no merging
            None,
            None,
            None,
            "https://github.com/packit/packit",
            "feb41e5",
            ".",
            False,
        ),
    ],
)
def test_test_repo(
    fmf_url,
    fmf_ref,
    fmf_path,
    result_url,
    result_ref,
    result_path,
    merge_pr_in_ci,
):
    tf_api = "https://api.dev.testing-farm.io/v0.1/"
    tf_token = "very-secret"
    ps_deployment = Deployment.stg
    repo = "packit"
    source_project_url = "https://github.com/packit/packit"
    git_ref = "master"
    namespace = "packit-service"
    commit_sha = "feb41e5"
    tag_name = None
    copr_owner = "me"
    copr_project = "cool-project"
    chroot = "centos-stream-x86_64"
    compose = "Fedora-Rawhide"

    service_config = ServiceConfig.get_service_config()
    service_config.testing_farm_api_url = tf_api
    service_config.testing_farm_secret = tf_token
    service_config.deployment = ps_deployment
    service_config.comment_command_prefix = "/packit-dev"

    package_config = flexmock(jobs=[])
    pr = flexmock(
        source_project=flexmock(
            get_web_url=lambda: source_project_url,
        ),
        target_project=flexmock(get_web_url=lambda: "https://github.com/target/bar"),
        head_commit=commit_sha,
        target_branch_head_commit="abcdefgh",
        source_branch="the-source-branch",
        target_branch="the-target-branch",
    )
    project = flexmock(
        repo=repo,
        namespace=namespace,
        service="GitHub",
        get_git_urls=lambda: {"git": f"{source_project_url}.git"},
        get_pr=lambda id_: pr,
        full_repo_name=f"{namespace}/{repo}",
    )
    metadata = flexmock(
        trigger=flexmock(),
        commit_sha=commit_sha,
        tag_name=tag_name,
        git_ref=git_ref,
        project_url=source_project_url,
        pr_id=123,
        event_dict={"comment": ""},
    )
    db_project_object = flexmock()

    job_helper = TFJobHelper(
        service_config=service_config,
        package_config=package_config,
        project=project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
        job_config=JobConfig(
            type=JobType.tests,
            trigger=JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    fmf_url=fmf_url,
                    fmf_ref=fmf_ref,
                    fmf_path=fmf_path,
                    merge_pr_in_ci=merge_pr_in_ci,
                ),
            },
        ),
    )
    job_helper = flexmock(job_helper)

    job_helper.should_receive("job_owner").and_return(copr_owner)
    job_helper.should_receive("job_project").and_return(copr_project)

    flexmock(TFClient).should_receive("distro2compose").and_return(compose)

    build_id = 1
    copr_build_id = "22"
    # URLs shortened for clarity
    log_url = "https://copr-be.cloud.fedoraproject.org/results/.../builder-live.log"
    srpm_url = f"https://download.copr.fedorainfracloud.org/results/.../{repo}-0.1-1.src.rpm"
    copr_build = flexmock(
        id=build_id,
        build_id=copr_build_id,
        built_packages=[
            {
                "name": repo,
                "version": "0.1",
                "release": "1",
                "arch": "noarch",
                "epoch": "0",
            },
        ],
        build_logs_url=log_url,
        owner="mf",
        project_name="tree",
        target=chroot,
    )
    copr_build.should_receive("get_srpm_build").and_return(flexmock(url=srpm_url))

    payload = job_helper._payload(chroot, compose=compose, build=copr_build)
    assert payload.get("test")
    assert payload["test"].get("tmt")
    assert payload["test"]["tmt"].get("url") == result_url
    assert payload["test"]["tmt"].get("ref") == result_ref
    assert payload["test"]["tmt"].get("path") == result_path

    # if custom fmf tests are not defined or we're not merging, we don't pass the
    # merge SHA
    merge_sha_should_be_none = fmf_url or not merge_pr_in_ci
    assert (merge_sha_should_be_none and payload["test"]["tmt"].get("merge_sha") is None) or (
        not merge_sha_should_be_none and payload["test"]["tmt"].get("merge_sha") == "abcdefgh"
    )


def test_get_request_details():
    request_id = "123abc"
    request = {
        "id": request_id,
        "environments_requested": [
            {"arch": "x86_64", "os": {"compose": "Fedora-Rawhide"}},
        ],
        "result": {"overall": "passed", "summary": "all ok"},
    }
    request_response = flexmock(status_code=200)
    request_response.should_receive("json").and_return(request)
    flexmock(
        TFClient,
        send_testing_farm_request=request_response,
    )
    details = TFClient.get_request_details(request_id)
    assert details == request


@pytest.mark.parametrize(
    ("copr_build", "wait_for_build"),
    [
        (
            flexmock(
                commit_sha="1111111111111111111111111111111111111111",
                status=BuildStatus.success,
                group_of_targets=flexmock(runs=[flexmock(test_run_group=None)]),
            ),
            False,
        ),
        (
            flexmock(
                id=1,
                commit_sha="1111111111111111111111111111111111111111",
                status=BuildStatus.pending,
                group_of_targets=flexmock(runs=[flexmock(test_run_group=None)]),
            ),
            True,
        ),
        (
            flexmock(
                id=1,
                status=BuildStatus.success,
                # run_testing_farm should not be called for the existing target
                group_of_targets=flexmock(
                    runs=[
                        flexmock(
                            test_run_group=flexmock(
                                grouped_targets=[
                                    flexmock(
                                        target="foo",
                                        status=TestingFarmResult.new,
                                        copr_builds=[
                                            flexmock(status=BuildStatus.success),
                                        ],
                                    ),
                                ],
                            ),
                        ),
                    ],
                ),
            ),
            False,
        ),
    ],
)
def test_trigger_build(copr_build, wait_for_build, monkeypatch):
    monkeypatch.setattr(urls, "DASHBOARD_URL", "https://dashboard.localhost")
    valid_commit_sha = "1111111111111111111111111111111111111111"

    package_config = PackageConfig(packages={"package": CommonPackageConfig()})
    job_config = JobConfig(
        type=JobType.tests,
        trigger=JobConfigTriggerType.pull_request,
        packages={
            "package": CommonPackageConfig(
                spec_source_id=1,
            ),
        },
    )
    job_config._files_to_sync_used = False
    package_config.jobs = [job_config]
    package_config.spec_source_id = 1

    event = {
        "event_type": "CoprBuildEndEvent",
        "commit_sha": valid_commit_sha,
        "targets_override": ["target-x86_64"],
    }

    flexmock(TFJobHelper).should_receive("get_latest_copr_build").and_return(copr_build)

    if copr_build and copr_build.status == BuildStatus.success:
        flexmock(TFJobHelper).should_receive("run_testing_farm").and_return(
            TaskResults(success=True, details={}),
        ).twice()
    targets = {"target-x86_64", "another-target-x86_64"}
    tests = [
        flexmock(
            copr_builds=[
                flexmock(
                    id=1,
                    status=copr_build.status if copr_build else BuildStatus.pending,
                ),
            ],
            target=target,
            status=TestingFarmResult.new,
        )
        for target in targets
    ]
    flexmock(TFTTestRunTargetModel).should_receive("create").and_return(
        *tests,
    ).one_by_one()
    flexmock(PipelineModel).should_receive("create").and_return(flexmock())
    flexmock(TFTTestRunGroupModel).should_receive("create").and_return(
        flexmock(grouped_targets=tests),
    )

    if wait_for_build:
        for target in targets:
            flexmock(TFJobHelper).should_receive(
                "report_status_to_tests_for_test_target",
            ).with_args(
                state=BaseCommitStatus.pending,
                description="The latest build has not finished yet, "
                "waiting until it finishes before running tests for it.",
                target=target,
                url="https://dashboard.localhost/jobs/copr/1",
            )

    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(targets)

    tf_handler = TestingFarmHandler(
        package_config,
        job_config,
        event,
        celery_task=flexmock(request=flexmock(retries=0)),
    )
    flexmock(tf_handler).should_receive("project").and_return(
        flexmock().should_receive("get_web_url").and_return("https://foo.bar").mock(),
    )
    tf_handler._db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        project_event_model_type=ProjectEventModelType.pull_request,
        id=11,
    )
    tf_handler.run()


def test_trigger_build_manual_tests_dont_report(monkeypatch):
    monkeypatch.setattr(urls, "DASHBOARD_URL", "https://dashboard.localhost")
    copr_build = flexmock(
        id=1,
        commit_sha="1111111111111111111111111111111111111111",
        status=BuildStatus.pending,
        group_of_targets=flexmock(runs=[flexmock(test_run_group=None)]),
    )
    valid_commit_sha = "1111111111111111111111111111111111111111"

    package_config = PackageConfig(packages={"package": CommonPackageConfig()})
    job_config = JobConfig(
        type=JobType.tests,
        trigger=JobConfigTriggerType.pull_request,
        manual_trigger=True,
        packages={
            "package": CommonPackageConfig(
                spec_source_id=1,
            ),
        },
    )
    job_config._files_to_sync_used = False
    package_config.jobs = [job_config]
    package_config.spec_source_id = 1

    event = {
        "event_type": "CoprBuildEndEvent",
        "commit_sha": valid_commit_sha,
        "targets_override": ["target-x86_64"],
    }

    flexmock(TFJobHelper).should_receive("get_latest_copr_build").and_return(copr_build)

    targets = {"target-x86_64", "another-target-x86_64"}
    tests = [
        flexmock(
            copr_builds=[
                flexmock(
                    id=1,
                    status=copr_build.status if copr_build else BuildStatus.pending,
                ),
            ],
            target=target,
            status=TestingFarmResult.new,
        )
        for target in targets
    ]
    flexmock(TFTTestRunTargetModel).should_receive("create").and_return(
        *tests,
    ).one_by_one()
    flexmock(PipelineModel).should_receive("create").and_return(flexmock())
    flexmock(TFTTestRunGroupModel).should_receive("create").and_return(
        flexmock(grouped_targets=tests),
    )

    for target in targets:
        flexmock(TFJobHelper).should_receive(
            "report_status_to_tests_for_test_target",
        ).with_args(
            state=BaseCommitStatus.neutral,
            description="The latest build has not finished yet. "
            "Please retrigger the tests once it has finished.",
            target=target,
            url="https://dashboard.localhost/jobs/copr/1",
        )

    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(targets)

    tf_handler = TestingFarmHandler(
        package_config,
        job_config,
        event,
        celery_task=flexmock(request=flexmock(retries=0)),
    )
    flexmock(tf_handler).should_receive("project").and_return(
        flexmock().should_receive("get_web_url").and_return("https://foo.bar").mock(),
    )
    tf_handler._db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        project_event_model_type=ProjectEventModelType.pull_request,
        id=11,
    )
    tf_handler.run()


@pytest.mark.parametrize(
    ("job_fmf_url", "job_use_target_repo_for_fmf_url", "pr_id", "fmf_url"),
    [
        # custom set URL
        ("https://custom.xyz/mf/fmf/", False, None, "https://custom.xyz/mf/fmf/"),
        # PR, from fork
        (None, False, 42, "https://github.com/mf/packit"),
        # if from branch
        (None, False, None, "https://github.com/packit/packit"),
        (None, True, 42, "https://github.com/packit/packit"),
    ],
)
def test_fmf_url(job_fmf_url, job_use_target_repo_for_fmf_url, pr_id, fmf_url):
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                fmf_url=job_fmf_url, use_target_repo_for_fmf_url=job_use_target_repo_for_fmf_url
            ),
        },
    )
    metadata = flexmock(pr_id=pr_id)

    git_project = flexmock()
    if job_fmf_url is not None:
        git_project.should_receive("get_pr").never()
    elif pr_id is not None:
        git_project.should_receive("get_pr").with_args(pr_id).and_return(
            flexmock(
                source_project=flexmock()
                .should_receive("get_web_url")
                .and_return("https://github.com/mf/packit")
                .mock(),
            ),
        )
        if job_use_target_repo_for_fmf_url:
            git_project.should_receive("get_web_url").and_return(
                "https://github.com/packit/packit",
            ).once()
    else:
        git_project.should_receive("get_web_url").and_return(
            "https://github.com/packit/packit",
        ).once()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock())
        .mock(),
        job_config=job_config,
    )

    assert helper.fmf_url == fmf_url


def test_get_additional_builds():
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my-namespace/my-repo#10"},
    )

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )
    additional_copr_build = flexmock(
        target="test-target",
    )
    pr = flexmock(id=16, job_config_trigger_type=JobConfigTriggerType.pull_request)
    pr.should_receive("get_copr_builds").and_return([additional_copr_build])

    flexmock(PullRequestModel).should_receive("get").with_args(
        pr_id=10,
        namespace="my-namespace",
        repo_name="my-repo",
        project_url="https://github.com/my-namespace/my-repo",
    ).and_return(pr)

    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(
        {"test-target", "another-test-target"},
    )

    flexmock(packit_service.worker.helpers.testing_farm).should_receive(
        "filter_most_recent_target_models_by_status",
    ).with_args(
        models=[additional_copr_build],
        statuses_to_filter_with=[BuildStatus.success],
    ).and_return(
        {additional_copr_build},
    ).once()

    additional_copr_builds = helper.get_copr_builds_from_other_pr()

    assert additional_copr_builds.get("test-target") == [additional_copr_build]
    assert additional_copr_builds.get("another-test-target") == []


def test_get_additional_builds_pr_not_in_db():
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my-namespace/my-repo#10"},
    )

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )

    flexmock(PullRequestModel).should_receive("get").with_args(
        pr_id=10,
        namespace="my-namespace",
        repo_name="my-repo",
        project_url="https://github.com/my-namespace/my-repo",
    ).and_return()

    additional_copr_builds = helper.get_copr_builds_from_other_pr()

    assert additional_copr_builds is None


def test_get_additional_builds_builds_not_in_db():
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my-namespace/my-repo#10"},
    )

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )

    flexmock(PullRequestModel).should_receive("get").with_args(
        pr_id=10,
        namespace="my-namespace",
        repo_name="my-repo",
        project_url="https://github.com/my-namespace/my-repo",
    ).and_return(
        flexmock(id=16, job_config_trigger_type=JobConfigTriggerType.pull_request)
        .should_receive("get_copr_builds")
        .and_return([])
        .mock(),
    )
    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(
        {"test-target", "another-test-target"},
    )
    additional_copr_builds = helper.get_copr_builds_from_other_pr()

    assert additional_copr_builds is None


def test_get_additional_builds_wrong_format():
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my/namespace/my-repo#10"},
    )

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )

    additional_copr_builds = helper.get_copr_builds_from_other_pr()

    assert additional_copr_builds is None


@pytest.mark.parametrize(
    ("chroot,build,additional_builds,result"),
    [
        (
            "centos-stream-x86_64",
            flexmock(
                build_id="123456",
                built_packages=[
                    {
                        "arch": "x86_64",
                        "epoch": 0,
                        "name": "cool-project",
                        "release": "2.el8",
                        "version": "0.1.0",
                    },
                    {
                        "arch": "src",
                        "epoch": 0,
                        "name": "cool-project",
                        "release": "2.el8",
                        "version": "0.1.0",
                    },
                ],
            ),
            [
                flexmock(
                    build_id="54321",
                    built_packages=[
                        {
                            "arch": "x86_64",
                            "epoch": 0,
                            "name": "not-cool-project",
                            "release": "2.el8",
                            "version": "0.1.0",
                        },
                        {
                            "arch": "src",
                            "epoch": 0,
                            "name": "not-cool-project",
                            "release": "2.el8",
                            "version": "0.1.0",
                        },
                    ],
                ),
            ],
            [
                {
                    "id": "123456:centos-stream-x86_64",
                    "type": "fedora-copr-build",
                    "packages": ["cool-project-0.1.0-2.el8.x86_64"],
                },
                {
                    "id": "54321:centos-stream-x86_64",
                    "type": "fedora-copr-build",
                    "packages": ["not-cool-project-0.1.0-2.el8.x86_64"],
                },
            ],
        ),
        (
            "centos-stream-x86_64",
            flexmock(
                build_id="123456",
                built_packages=[
                    {
                        "arch": "x86_64",
                        "epoch": 0,
                        "name": "cool-project",
                        "release": "2.el8",
                        "version": "0.1.0",
                    },
                    {
                        "arch": "src",
                        "epoch": 0,
                        "name": "cool-project",
                        "release": "2.el8",
                        "version": "0.1.0",
                    },
                ],
            ),
            None,
            [
                {
                    "id": "123456:centos-stream-x86_64",
                    "type": "fedora-copr-build",
                    "packages": ["cool-project-0.1.0-2.el8.x86_64"],
                },
            ],
        ),
    ],
)
def test_get_artifacts(chroot, build, additional_builds, result):
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my/namespace/my-repo#10"},
    )

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )

    artifacts = helper._get_artifacts(
        chroot=chroot,
        build=build,
        additional_builds=additional_builds,
    )

    assert artifacts == result


def _make_get_artifacts_helper(job_config):
    metadata = flexmock(
        event_dict={"comment": "/packit-dev test my/namespace/my-repo#10"},
    )
    return TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=flexmock(),
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )


def test_get_artifacts_skip_install():
    """With skip_install enabled, every Copr artifact (main build and additional
    builds from other PRs) carries 'install': False.
    """
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        skip_install=True,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    helper = _make_get_artifacts_helper(job_config)

    build = flexmock(
        build_id="123456",
        built_packages=[
            {
                "arch": "x86_64",
                "epoch": 0,
                "name": "cool-project",
                "release": "2.el8",
                "version": "0.1.0",
            },
        ],
    )
    additional_builds = [
        flexmock(
            build_id="54321",
            built_packages=[
                {
                    "arch": "x86_64",
                    "epoch": 0,
                    "name": "not-cool-project",
                    "release": "2.el8",
                    "version": "0.1.0",
                },
            ],
        ),
    ]

    artifacts = helper._get_artifacts(
        chroot="centos-stream-x86_64",
        build=build,
        additional_builds=additional_builds,
    )

    assert artifacts == [
        {
            "id": "123456:centos-stream-x86_64",
            "type": "fedora-copr-build",
            "packages": ["cool-project-0.1.0-2.el8.x86_64"],
            "install": False,
        },
        {
            "id": "54321:centos-stream-x86_64",
            "type": "fedora-copr-build",
            "packages": ["not-cool-project-0.1.0-2.el8.x86_64"],
            "install": False,
        },
    ]


def test_get_artifacts_skip_install_independent_of_skip_build():
    """skip_install is independent of skip_build: even when the main build is
    not attached (skip_build), additional builds still carry 'install': False.
    """
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        skip_build=True,
        skip_install=True,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    helper = _make_get_artifacts_helper(job_config)

    additional_builds = [
        flexmock(
            build_id="54321",
            built_packages=[
                {
                    "arch": "x86_64",
                    "epoch": 0,
                    "name": "not-cool-project",
                    "release": "2.el8",
                    "version": "0.1.0",
                },
            ],
        ),
    ]

    artifacts = helper._get_artifacts(
        chroot="centos-stream-x86_64",
        build=None,
        additional_builds=additional_builds,
    )

    assert artifacts == [
        {
            "id": "54321:centos-stream-x86_64",
            "type": "fedora-copr-build",
            "packages": ["not-cool-project-0.1.0-2.el8.x86_64"],
            "install": False,
        },
    ]


@pytest.mark.parametrize(
    "jobs,event,should_pass",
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
            {"event_type": "github.pr.Action", "commit_sha": "abcdef"},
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
            {"event_type": "github.pr.Action", "commit_sha": "abcdef"},
            False,
            id="multiple_test_jobs_build_required",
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
            {"event_type": "github.pr.Action", "commit_sha": "abcdef"},
            True,
            id="multiple_test_jobs_build_required_internal_job_skip_build",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={"package": CommonPackageConfig()},
                    manual_trigger=False,
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="public",
                        ),
                    },
                    manual_trigger=False,
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    skip_build=True,
                    manual_trigger=True,
                    packages={
                        "package": CommonPackageConfig(
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            {"event_type": "github.pr.Action", "commit_sha": "abcdef"},
            True,
            id="multiple_test_jobs_build_required_internal_job_skip_build_manual_trigger",
        ),
    ],
)
def test_check_if_actor_can_run_job_and_report(jobs, event, should_pass):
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

    if not should_pass:
        flexmock(TFJobHelper).should_receive("report_status_to_tests").once()

    event.update({"actor": "actor", "project_url": "url"})

    assert TestingFarmHandler.pre_check(package_config, jobs[0], event) == should_pass


@pytest.mark.parametrize(
    "target,use_internal_tf,supported",
    [
        ("distro-aarch64", True, True),
        ("distro-x86_64", True, True),
        ("distro-aarch64", False, True),
        ("distro-x86_64", False, True),
        ("distro-ppc64le", True, True),
        ("distro-s390x", True, True),
        ("distro-ppc64le", False, False),
        ("distro-s390x", False, False),
    ],
)
def test_is_supported_architecture(target, use_internal_tf, supported):
    service_config = ServiceConfig.get_service_config()
    client = TFClient(
        api_url=service_config.testing_farm_api_url,
        token=service_config.testing_farm_secret,
        use_internal_tf=use_internal_tf,
    )
    if not supported:
        flexmock(TFJobHelper).should_receive("report_status_to_tests_for_test_target")

    assert client.is_supported_architecture(target.rsplit("-", 1)[1]) == supported


@pytest.mark.parametrize(
    "comment,expected_identifier,expected_labels,expected_pr_args,expected_envs",
    [
        (
            "/packit-dev test --identifier my-id-1 --labels label1,label2 namespace-1/repo-1#33",
            "my-id-1",
            ["label1", "label2"],
            ["namespace-1/repo-1#33"],
            None,
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --identifier my-id-2",
            "my-id-2",
            None,
            ["namespace-2/repo-2#36"],
            None,
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --labels label1 --identifier my-id-2",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            None,
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --labels label1 --id my-id-2",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            None,
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --labels label1 -i my-id-2",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            None,
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --labels label1 -i my-id-2 "
            "--env IP_FAMILY=ipv6",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            {"IP_FAMILY": "ipv6"},
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --env INSTALL_TYPE=bundle --labels label1"
            " -i my-id-2 --env IP_FAMILY=ipv6",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            {"INSTALL_TYPE": "bundle", "IP_FAMILY": "ipv6"},
        ),
        (
            "/packit-dev test namespace-2/repo-2#36 --env INSTALL_TYPE= --labels label1"
            " -i my-id-2 --env IP_FAMILY=ipv6",
            "my-id-2",
            ["label1"],
            ["namespace-2/repo-2#36"],
            {"IP_FAMILY": "ipv6", "INSTALL_TYPE": ""},
        ),
        # Test GitHub URL format (auto-converted by GitHub)
        (
            "/packit-dev test https://github.com/kontura/librepo/pull/4",
            None,
            None,
            ["kontura/librepo#4"],
            None,
        ),
        (
            "/packit-dev test https://github.com/namespace-3/repo-3/pull/42 --identifier my-id-3",
            "my-id-3",
            None,
            ["namespace-3/repo-3#42"],
            None,
        ),
        (
            "/packit-dev test --labels label1,label2 https://github.com/namespace-4/repo-4/pull/99",
            None,
            ["label1", "label2"],
            ["namespace-4/repo-4#99"],
            None,
        ),
        # Test multiple PR arguments
        (
            "/packit-dev test namespace-1/repo-1#10 namespace-2/repo-2#20",
            None,
            None,
            ["namespace-1/repo-1#10", "namespace-2/repo-2#20"],
            None,
        ),
        (
            "/packit-dev test namespace-1/repo-1#10 "
            "https://github.com/namespace-2/repo-2/pull/20 -i my-id",
            "my-id",
            None,
            ["namespace-1/repo-1#10", "namespace-2/repo-2#20"],
            None,
        ),
    ],
)
def test_parse_comment_arguments(
    comment: str,
    expected_identifier: str,
    expected_labels: list[str],
    expected_pr_args: list[str],
    expected_envs: dict[str, str],
):
    job_config = JobConfig(
        trigger=JobConfigTriggerType.pull_request,
        type=JobType.tests,
        packages={
            "package": CommonPackageConfig(
                _targets=["test-target", "another-test-target"],
            ),
        },
    )
    metadata = flexmock(event_dict={"comment": comment})

    git_project = flexmock()

    helper = TFJobHelper(
        service_config=flexmock(comment_command_prefix="/packit-dev"),
        package_config=flexmock(jobs=[]),
        project=git_project,
        metadata=metadata,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request))
        .mock(),
        job_config=job_config,
    )

    assert helper.comment_arguments.pr_arguments == expected_pr_args
    assert helper.comment_arguments.identifier == expected_identifier
    assert helper.comment_arguments.labels == expected_labels
    assert helper.comment_arguments.envs == expected_envs


class TestGetRunningJobs:
    """Tests for TFJobHelper.get_running_jobs() cancel-scoping logic."""

    @staticmethod
    def _make_helper(
        identifier=None,
        tests_targets_override=None,
        skip_build=False,
        cancel_cutoff_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
    ):
        job_config = JobConfig(
            trigger=JobConfigTriggerType.pull_request,
            type=JobType.tests,
            packages={
                "package": CommonPackageConfig(
                    identifier=identifier,
                    skip_build=skip_build,
                    _targets=["fedora-42-x86_64", "fedora-43-x86_64"],
                ),
            },
        )
        metadata = flexmock(
            cancel_cutoff_time=cancel_cutoff_time,
            event_dict={"comment": "/packit test"},
        )
        db_project_event = (
            flexmock(
                type=ProjectEventModelType.pull_request,
                event_id=42,
            )
            .should_receive("get_project_event_object")
            .and_return(
                flexmock(job_config_trigger_type=JobConfigTriggerType.pull_request),
            )
            .mock()
        )
        helper = TFJobHelper(
            service_config=flexmock(
                comment_command_prefix="/packit",
                deployment=Deployment.prod,
            ),
            package_config=flexmock(jobs=[]),
            project=flexmock(),
            metadata=metadata,
            db_project_event=db_project_event,
            job_config=job_config,
            tests_targets_override=tests_targets_override,
        )
        helper._tft_client = flexmock(default_ranch="public")
        return helper

    def test_no_db_project_event(self):
        helper = self._make_helper()
        helper.db_project_event = None
        assert list(helper.get_running_jobs()) == []

    def test_no_cancel_cutoff_time(self):
        helper = self._make_helper(cancel_cutoff_time=None)
        assert list(helper.get_running_jobs()) == []

    def test_check_rerun_passes_identifier_and_target(self):
        """Re-running testing-farm:fedora-43-x86_64:full should pass both
        identifier='full' and targets={'fedora-43-x86_64'}."""
        helper = self._make_helper(
            identifier="full",
            tests_targets_override={("fedora-43-x86_64", "full")},
        )
        sentinel = [flexmock()]
        flexmock(TFTTestRunGroupModel).should_receive("get_running").with_args(
            project_event_type=ProjectEventModelType.pull_request,
            event_id=42,
            ranch="public",
            created_before=helper.metadata.cancel_cutoff_time,
            has_copr_build=True,
            identifier="full",
            targets={"fedora-43-x86_64"},
        ).and_return(sentinel).once()
        assert list(helper.get_running_jobs()) == sentinel

    def test_retest_failed_passes_identifier_and_multiple_targets(self):
        """retest-failed with multiple failed targets for the same identifier
        should pass all of them in the targets set."""
        helper = self._make_helper(
            identifier="full",
            tests_targets_override={
                ("fedora-42-x86_64", "full"),
                ("fedora-43-x86_64", "full"),
            },
        )
        sentinel = [flexmock()]
        flexmock(TFTTestRunGroupModel).should_receive("get_running").with_args(
            project_event_type=ProjectEventModelType.pull_request,
            event_id=42,
            ranch="public",
            created_before=helper.metadata.cancel_cutoff_time,
            has_copr_build=True,
            identifier="full",
            targets={"fedora-42-x86_64", "fedora-43-x86_64"},
        ).and_return(sentinel).once()
        assert list(helper.get_running_jobs()) == sentinel

    def test_comment_trigger_passes_identifier_only(self):
        """/packit test --identifier full should pass identifier='full'
        but targets=None (cancel all targets for that identifier)."""
        helper = self._make_helper(
            identifier="full",
            tests_targets_override=None,
        )
        sentinel = [flexmock()]
        flexmock(TFTTestRunGroupModel).should_receive("get_running").with_args(
            project_event_type=ProjectEventModelType.pull_request,
            event_id=42,
            ranch="public",
            created_before=helper.metadata.cancel_cutoff_time,
            has_copr_build=True,
            identifier="full",
            targets=None,
        ).and_return(sentinel).once()
        assert list(helper.get_running_jobs()) == sentinel

    def test_comment_trigger_no_identifier(self):
        """/packit test (no identifier) should pass identifier=None
        and targets=None."""
        helper = self._make_helper(
            identifier=None,
            tests_targets_override=None,
        )
        sentinel = [flexmock()]
        flexmock(TFTTestRunGroupModel).should_receive("get_running").with_args(
            project_event_type=ProjectEventModelType.pull_request,
            event_id=42,
            ranch="public",
            created_before=helper.metadata.cancel_cutoff_time,
            has_copr_build=True,
            identifier=None,
            targets=None,
        ).and_return(sentinel).once()
        assert list(helper.get_running_jobs()) == sentinel

    def test_override_with_different_identifier_returns_early(self):
        """If tests_targets_override contains targets for a different identifier,
        get_running_jobs should return early without querying."""
        helper = self._make_helper(
            identifier="full",
            tests_targets_override={("fedora-43-x86_64", "sanity")},
        )
        flexmock(TFTTestRunGroupModel).should_receive("get_running").never()
        assert list(helper.get_running_jobs()) == []

    def test_cancel_running_tests_calls_cancel_and_sets_status(self):
        run1 = flexmock(pipeline_id="abc-123")
        run2 = flexmock(pipeline_id="def-456")
        run1.should_receive("set_status").with_args(
            TestingFarmResult.cancel_requested,
        ).once()
        run2.should_receive("set_status").with_args(
            TestingFarmResult.cancel_requested,
        ).once()

        helper = self._make_helper(identifier="full")
        flexmock(helper).should_receive("get_running_jobs").and_return([run1, run2])
        helper._tft_client.should_receive("cancel").with_args("abc-123").once()
        helper._tft_client.should_receive("cancel").with_args("def-456").once()

        helper.cancel_running_tests()

    def test_cancel_running_tests_noop_when_nothing_running(self):
        helper = self._make_helper(identifier="full")
        flexmock(helper).should_receive("get_running_jobs").and_return([])
        helper._tft_client.should_receive("cancel").never()
        helper.cancel_running_tests()


class TestIsFreshlyBranchedFedora:
    @pytest.fixture(autouse=True)
    def _mock_aliases(self):
        from packit.config.aliases import Distro

        import packit_service.worker.helpers.testing_farm as tf_module

        flexmock(tf_module).should_receive("get_aliases").and_return(
            {
                "fedora-development": [
                    Distro("fedora-42", "f42"),
                    Distro("fedora-rawhide", "rawhide"),
                ],
            },
        )

    def test_branched_release_detected(self):
        assert TFJobHelper.is_freshly_branched_fedora("fedora-42") is True

    def test_rawhide_not_detected(self):
        assert TFJobHelper.is_freshly_branched_fedora("fedora-rawhide") is False

    def test_unknown_distro_not_detected(self):
        assert TFJobHelper.is_freshly_branched_fedora("fedora-99") is False

    def test_stable_distro_not_detected(self):
        assert TFJobHelper.is_freshly_branched_fedora("fedora-41") is False

    def test_non_fedora_not_detected(self):
        assert TFJobHelper.is_freshly_branched_fedora("centos-stream-9") is False

    def test_empty_development_list(self):
        import packit_service.worker.helpers.testing_farm as tf_module

        flexmock(tf_module).should_receive("get_aliases").and_return(
            {"fedora-development": []},
        )
        assert TFJobHelper.is_freshly_branched_fedora("fedora-42") is False


class TestTestingFarmClientRetry:
    """Tests for the retry mechanism configured on the TF API client."""

    def test_retry_strategy_is_configured(self):
        """Verify that the session retry strategy retries on 5xx status codes."""
        from urllib3.util.retry import Retry

        service_config = ServiceConfig.get_service_config()
        client = TFClient(
            api_url=service_config.testing_farm_api_url,
            token=service_config.testing_farm_secret,
        )
        adapter = client.session.get_adapter("https://example.com")
        retry = adapter.max_retries

        assert isinstance(retry, Retry)
        assert retry.total == 5
        assert retry.backoff_factor == 1
        assert 500 in retry.status_forcelist
        assert 502 in retry.status_forcelist
        assert 503 in retry.status_forcelist
        assert 504 in retry.status_forcelist

    def test_retry_allows_post_and_delete(self):
        """Verify that POST and DELETE methods are retried (needed for TF
        request submission and cancellation)."""
        from urllib3.util.retry import Retry

        service_config = ServiceConfig.get_service_config()
        client = TFClient(
            api_url=service_config.testing_farm_api_url,
            token=service_config.testing_farm_secret,
        )
        adapter = client.session.get_adapter("https://example.com")
        retry = adapter.max_retries

        assert isinstance(retry, Retry)
        allowed = retry.allowed_methods
        assert "GET" in allowed
        assert "POST" in allowed
        assert "DELETE" in allowed


def _make_tf_handler(jobs, test_job_index=-1):
    package_config = PackageConfig(
        jobs=jobs,
        packages={"package": CommonPackageConfig()},
    )
    event = {
        "event_type": "github.pr.Comment",
        "commit_sha": "1111111111111111111111111111111111111111",
        "pr_id": 1,
        "project_url": "https://github.com/packit/ogr",
        "comment": "/packit test",
    }
    handler = TestingFarmHandler(
        package_config=package_config,
        job_config=jobs[test_job_index],
        event=event,
        celery_task=flexmock(request=flexmock(retries=0)),
    )
    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        project_event_model_type=ProjectEventModelType.pull_request,
        id=11,
    )
    handler._db_project_object = db_project_object
    handler._db_project_event = (
        flexmock(id=1, type=ProjectEventModelType.pull_request, event_id=11)
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock()
    )
    flexmock(handler).should_receive("project").and_return(
        flexmock(
            service=flexmock(instance_url="https://github.com", hostname="github.com"),
            namespace="packit",
            repo="ogr",
        )
        .should_receive("get_web_url")
        .and_return("https://github.com/packit/ogr")
        .mock(),
    )
    return handler


def test_run_with_copr_builds_reports_unmatched_test_target():
    jobs = [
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
            manual_trigger=True,
            packages={
                "package": CommonPackageConfig(
                    _targets=["rhel-9-x86_64"],
                    use_internal_tf=True,
                ),
            },
        ),
    ]
    flexmock(CoprHelper, get_valid_build_targets=get_build_targets)
    flexmock(TFJobHelper).should_receive("get_latest_copr_build").with_args(
        target="rhel-9-x86_64",
        commit_sha="1111111111111111111111111111111111111111",
    ).and_return(None).once()
    flexmock(TFJobHelper).should_receive("report_status_to_tests_for_chroot").never()

    reported = []
    flexmock(StatusReporter).should_receive("report").replace_with(
        lambda **kwargs: reported.append(kwargs),
    )

    handler = _make_tf_handler(jobs)
    failed = {}
    handler.run_with_copr_builds(targets=["rhel-9-x86_64"], failed=failed)

    assert failed == {}
    assert len(reported) == 1
    assert reported[0]["check_names"] == "testing-farm:rhel-9-x86_64"
    assert reported[0]["state"] == BaseCommitStatus.error
    assert reported[0]["url"] == DOCS_TESTING_FARM
    assert reported[0]["description"] == (
        "Test target 'rhel-9-x86_64' does not match any build chroot."
    )
    assert "`epel-10-x86_64`, `epel-9-x86_64`" in reported[0]["markdown_content"]


def test_run_with_copr_builds_partial_mismatch_with_mapped_target():
    jobs = [
        JobConfig(
            type=JobType.copr_build,
            trigger=JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    _targets=["fedora-40-x86_64"],
                ),
            },
        ),
        JobConfig(
            type=JobType.tests,
            trigger=JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    _targets={
                        "fedora-40-x86_64": {},
                        "epel-9-x86_64": {"distros": ["rhel-9"]},
                    },
                ),
            },
        ),
    ]
    flexmock(CoprHelper, get_valid_build_targets=get_build_targets)

    copr_build = flexmock(
        id=42,
        status=BuildStatus.success,
        group_of_targets=flexmock(runs=[flexmock(test_run_group=None)]),
    )
    flexmock(TFJobHelper).should_receive("get_latest_copr_build").with_args(
        target="fedora-40-x86_64",
        commit_sha="1111111111111111111111111111111111111111",
    ).and_return(copr_build).once()
    flexmock(TFJobHelper).should_receive("get_latest_copr_build").with_args(
        target="epel-9-x86_64",
        commit_sha="1111111111111111111111111111111111111111",
    ).and_return(None).once()

    test_run = flexmock(
        copr_builds=[copr_build],
        target="fedora-40-x86_64",
        status=TestingFarmResult.new,
    )
    flexmock(PipelineModel).should_receive("create").and_return(flexmock())
    flexmock(TFTTestRunGroupModel).should_receive("create").and_return(
        flexmock(grouped_targets=[test_run]),
    )
    flexmock(TFTTestRunTargetModel).should_receive("create").and_return(test_run).once()
    flexmock(TFJobHelper).should_receive("run_testing_farm").with_args(
        test_run=test_run,
        build=copr_build,
    ).and_return(TaskResults(success=True, details={})).once()

    reported = []
    flexmock(StatusReporter).should_receive("report").replace_with(
        lambda **kwargs: reported.append(kwargs),
    )

    handler = _make_tf_handler(jobs)
    failed = {}
    handler.run_with_copr_builds(
        targets=["fedora-40-x86_64", "rhel-9-x86_64"],
        failed=failed,
    )

    assert failed == {}
    assert len(reported) == 1
    assert reported[0]["check_names"] == "testing-farm:rhel-9-x86_64"
    assert reported[0]["state"] == BaseCommitStatus.error
    assert reported[0]["url"] == DOCS_TESTING_FARM
    assert (
        reported[0]["description"]
        == "Test target 'rhel-9-x86_64' (chroot 'epel-9-x86_64') does not match any build chroot."
    )


def test_run_with_copr_builds_missing_build_from_second_build_job_reports_neutral():
    jobs = [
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
                    _targets=["epel-9-x86_64"],
                ),
            },
        ),
    ]
    flexmock(CoprHelper, get_valid_build_targets=get_build_targets)
    flexmock(TFJobHelper).should_receive("get_latest_copr_build").with_args(
        target="epel-9-x86_64",
        commit_sha="1111111111111111111111111111111111111111",
    ).and_return(None).once()
    flexmock(TFJobHelper).should_receive("report_unmatched_test_target").never()

    reported = []
    flexmock(StatusReporter).should_receive("report").replace_with(
        lambda **kwargs: reported.append(kwargs),
    )

    handler = _make_tf_handler(jobs)
    failed = {}
    handler.run_with_copr_builds(targets=["centos-stream-9-x86_64"], failed=failed)

    assert failed == {}
    assert len(reported) == 1
    assert reported[0]["check_names"] == "testing-farm:centos-stream-9-x86_64"
    assert reported[0]["state"] == BaseCommitStatus.neutral
    assert "Missing successful Copr build for this target" in reported[0]["description"]
