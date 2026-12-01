# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

from typing import Optional

import pytest
from flexmock import flexmock
from github.MainClass import Github
from ogr.services.github import GithubProject
from ogr.services.pagure import PagureProject
from packit.config import JobConfigTriggerType
from packit.local_project import LocalProject
from packit.utils.koji_helper import KojiHelper

from packit_service.config import ServiceConfig
from packit_service.models import (
    BodhiUpdateGroupModel,
    BodhiUpdateTargetModel,
    GitBranchModel,
    KojiBuildGroupModel,
    KojiBuildTargetModel,
    KojiTagRequestGroupModel,
    KojiTagRequestTargetModel,
    PipelineModel,
    ProjectEventModel,
    ProjectEventModelType,
    ProjectReleaseModel,
    PullRequestModel,
    SidetagGroupModel,
    SidetagModel,
)
from packit_service.service.db_project_events import AddPullRequestEventToDb
from packit_service.worker.reporting.news import DistgitAnnouncement


@pytest.fixture
def mock_pr_functionality(request):
    packit_yaml = "{'specfile_path': 'the-specfile.spec', 'jobs':" + str(request.param) + "}"
    flexmock(
        GithubProject,
        full_repo_name="packit/hello-world",
        get_file_content=lambda path, ref, headers: packit_yaml,
        get_files=lambda ref, filter_regex: ["the-specfile.spec"],
        get_web_url=lambda: "https://github.com/the-namespace/the-repo",
        get_pr=lambda pr_id: flexmock(head_commit="12345"),
    )
    flexmock(Github, get_repo=lambda full_name_or_id: None)

    pr_model = (
        flexmock(PullRequestModel(pr_id=123))
        .should_receive("get_project_event_models")
        .and_return([flexmock(commit_sha="12345")])
        .mock()
    )
    project_event = (
        flexmock(ProjectEventModel(type=JobConfigTriggerType.pull_request, id=123456, event_id=123))
        .should_receive("get_project_event_object")
        .and_return(pr_model)
        .mock()
        .should_receive("set_packages_config")
        .mock()
    )
    flexmock(LocalProject, refresh_the_arguments=lambda: None)
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        project_event,
    )
    flexmock(ProjectEventModel).should_receive("get_by_id").with_args(
        123456,
    ).and_return(project_event)
    flexmock(PullRequestModel).should_receive("get_or_create").with_args(
        pr_id=123,
        namespace="packit",
        repo_name="hello-world",
        project_url="https://github.com/packit/hello-world",
    ).and_return(pr_model)
    flexmock(PullRequestModel).should_receive("get_by_id").with_args(123).and_return(
        pr_model,
    )


@pytest.fixture
def mock_push_functionality(request):
    packit_yaml = "{'specfile_path': 'the-specfile.spec', 'jobs':" + str(request.param) + "}"
    flexmock(
        GithubProject,
        full_repo_name="packit/hello-world",
        get_file_content=lambda path, ref, headers: packit_yaml,
        get_files=lambda ref, filter_regex: ["the-specfile.spec"],
        get_web_url=lambda: "https://github.com/the-namespace/the-repo",
        get_pr=lambda pr_id: flexmock(head_commit="12345"),
    )
    flexmock(Github, get_repo=lambda full_name_or_id: None)

    branch_model = (
        flexmock(GitBranchModel(name="main"))
        .should_receive("get_project_event_models")
        .and_return([flexmock(commit_sha="12345")])
        .mock()
    )
    project_event = (
        flexmock(ProjectEventModel(type=JobConfigTriggerType.commit, id=123456, event_id=123))
        .should_receive("get_project_event_object")
        .and_return(branch_model)
        .mock()
        .should_receive("set_packages_config")
        .mock()
    )

    flexmock(LocalProject, refresh_the_arguments=lambda: None)
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        project_event,
    )
    flexmock(ProjectEventModel).should_receive("get_by_id").with_args(
        123456,
    ).and_return(project_event)
    flexmock(GitBranchModel).should_receive("get_or_create").with_args(
        branch_name="main",
        namespace="packit",
        repo_name="hello-world",
        project_url="https://github.com/packit/hello-world",
    ).and_return(branch_model)
    flexmock(GitBranchModel).should_receive("get_by_id").with_args(123).and_return(
        branch_model,
    )


@pytest.fixture
def mock_release_functionality(request):
    packit_yaml = "{'specfile_path': 'the-specfile.spec', 'jobs':" + str(request.param) + "}"
    flexmock(
        GithubProject,
        full_repo_name="packit/hello-world",
        get_file_content=lambda path, ref, headers: packit_yaml,
        get_files=lambda ref, filter_regex: ["the-specfile.spec"],
        get_web_url=lambda: "https://github.com/the-namespace/the-repo",
        get_pr=lambda pr_id: flexmock(head_commit="12345"),
    )
    flexmock(Github, get_repo=lambda full_name_or_id: None)

    release_model = (
        flexmock(ProjectReleaseModel(tag_name="0.1.0"))
        .should_receive("get_project_event_models")
        .and_return([flexmock(commit_sha="12345")])
        .mock()
    )
    project_event = (
        flexmock(ProjectEventModel(type=JobConfigTriggerType.release, id=123456, event_id=123))
        .should_receive("get_project_event_object")
        .and_return(release_model)
        .mock()
        .should_receive("set_packages_config")
        .mock()
    )
    flexmock(LocalProject, refresh_the_arguments=lambda: None)
    flexmock(ProjectEventModel).should_receive("get_by_id").with_args(
        123456,
    ).and_return(project_event)
    flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
        project_event,
    )
    flexmock(ProjectReleaseModel).should_receive("get_by_id").with_args(123).and_return(
        release_model,
    )
    flexmock(ProjectReleaseModel).should_receive("get_or_create").with_args(
        tag_name="0.1.0",
        namespace="packit",
        repo_name="hello-world",
        project_url="https://github.com/packit/hello-world",
        commit_hash="0e5d8b51fd5dfa460605e1497d22a76d65c6d7fd",
    ).and_return(release_model)


@pytest.fixture
def downstream_pr_workflows_db_mocks():
    """
    Fixture factory for database model mocks used in Bodhi update and Koji build
    tests based on pull request events.
    """

    def _setup(
        package_name: str,
        project_url: str,
        package_namespace: str = "rpms",
        pr_id: int = 36,
        commit_sha: str = "beaf90bcecc51968a46663f8d6f092bfdc92e682",
    ):
        project_event = flexmock(
            job_config_trigger_type=JobConfigTriggerType.pull_request,
            project=flexmock(project_url=None),
            id=123,
            type=ProjectEventModelType.pull_request,
            event_id=12,
        )
        flexmock(AddPullRequestEventToDb).should_receive("db_project_object").and_return(
            project_event,
        )
        flexmock(PullRequestModel).should_receive("get_by_id").with_args(123).and_return(
            project_event,
        )
        run_model_flexmock = flexmock()
        db_project_object = flexmock(
            id=12,
            project_event_model_type=ProjectEventModelType.pull_request,
            job_config_trigger_type=JobConfigTriggerType.pull_request,
        )
        flexmock(ProjectEventModel).should_receive("get_or_create").with_args(
            type=ProjectEventModelType.pull_request,
            event_id=12,
            commit_sha=commit_sha,
        ).and_return(project_event)
        flexmock(PullRequestModel).should_receive("get_or_create").with_args(
            pr_id=pr_id,
            namespace=package_namespace,
            repo_name=package_name,
            project_url=project_url,
        ).and_return(db_project_object)
        flexmock(PipelineModel).should_receive("create").and_return(run_model_flexmock)

    return _setup


@pytest.fixture
def downstream_push_workflows_db_mocks():
    """
    Fixture factory for database model mocks used in Bodhi update and Koji build
    tests based on commit push events.
    """

    def _setup(
        package_name: str,
        project_url: str,
        package_namespace: str = "rpms",
        commit_sha: str = "po9j0813roafumnji90063290324jfa8rmfp0112",
        branch: str = "main",
    ):
        db_project_object = flexmock(
            id=9,
            job_config_trigger_type=JobConfigTriggerType.commit,
            project_event_model_type=ProjectEventModelType.branch_push,
        )
        db_project_event = (
            flexmock(type=ProjectEventModelType.branch_push, event_id=9)
            .should_receive("get_project_event_object")
            .and_return(db_project_object)
            .mock()
        )
        flexmock(ProjectEventModel).should_receive("get_or_create").with_args(
            type=ProjectEventModelType.branch_push,
            event_id=9,
            commit_sha=commit_sha,
        ).and_return(flexmock(type=ProjectEventModelType.branch_push, event_id=9))
        flexmock(GitBranchModel).should_receive("get_or_create").with_args(
            branch_name=branch,
            namespace=package_namespace,
            repo_name=package_name,
            project_url=project_url,
        ).and_return(db_project_object)
        flexmock(ProjectEventModel).should_receive("get_or_create").and_return(
            db_project_event,
        )
        flexmock(PipelineModel).should_receive("create")

    return _setup


@pytest.fixture
def bodhi_update_target_mocks():
    """Fixture factory for bodhi update group and target model mocks.
    Can be used for both regular and sidetag bodhi updates."""

    def _setup(target: str, nvr: str, include_sidetag: bool = True, sidetag: Optional[str] = None):

        group_model = flexmock(
            id=23,
            grouped_targets=[
                flexmock(
                    id=456,
                    target=target,
                    koji_nvrs=nvr,
                    sidetag=sidetag,
                    set_status=lambda x: None,
                    set_data=lambda x: None,
                    set_web_url=lambda x: None,
                    set_alias=lambda x: None,
                    set_update_creation_time=lambda x: None,
                ),
            ],
        )
        flexmock(BodhiUpdateGroupModel).should_receive("create").and_return(group_model)

        kwargs = {
            "target": target,
            "koji_nvrs": nvr,
            "status": "queued",
            "bodhi_update_group": group_model,
        }
        if include_sidetag:
            kwargs["sidetag"] = sidetag

        if sidetag:
            flexmock(BodhiUpdateTargetModel).should_receive(
                "get_last_successful_by_sidetag",
            ).with_args(sidetag).and_return(None)

        flexmock(BodhiUpdateTargetModel).should_receive(
            "get_all_successful_or_in_progress_by_nvrs",
        ).with_args(nvr).and_return(set())
        flexmock(BodhiUpdateTargetModel).should_receive("create").with_args(**kwargs).and_return()
        return group_model

    return _setup


@pytest.fixture
def koji_target_mocks():
    """
    Fixture factory for Koji build group and target model mocks.
    """

    def _setup(target: str, nvr: str):

        koji_build = flexmock(
            id=1,
            target=target,
            status="queued",
            sidetag=None,
            nvr=nvr,
            set_status=lambda x: None,
            set_task_id=lambda x: None,
            set_web_url=lambda x: None,
            set_build_logs_urls=lambda x: None,
            set_data=lambda x: None,
        )

        flexmock(KojiBuildTargetModel).should_receive("create").and_return(koji_build)
        flexmock(KojiBuildTargetModel).should_receive(
            "get_all_successful_or_in_progress_by_nvr",
        ).and_return({koji_build})

        flexmock(KojiBuildGroupModel).should_receive("create").and_return(
            flexmock(grouped_targets=[koji_build]),
        )

    return _setup


@pytest.fixture
def sidetag_koji_mocks():
    """Fixture factory for sidetag-specific Koji mocks."""

    def _setup(
        sidetag_group_name: str,
        target: str,
        sidetag_koji_name: str,
        package_name: str,
        nvr: str,
        build_id: int,
        task_id: int,
    ):
        sidetag_model = flexmock(
            koji_name=sidetag_koji_name,
            target=target,
            sidetag_group=flexmock(name=sidetag_group_name),
        )
        sidetag_group = flexmock(name=sidetag_group_name)
        flexmock(SidetagGroupModel).should_receive("get_or_create").with_args(
            sidetag_group_name,
        ).and_return(sidetag_group)
        flexmock(sidetag_group).should_receive("get_sidetag_by_target").with_args(
            target,
        ).and_return(sidetag_model)
        flexmock(KojiHelper).should_receive("get_tag_info").with_args(
            sidetag_koji_name,
        ).and_return(flexmock())

        flexmock(KojiHelper).should_receive("get_builds_in_tag").with_args(
            sidetag_koji_name,
        ).and_return(
            [
                {
                    "name": package_name,
                    "nvr": nvr,
                    "build_id": build_id,
                    "state": 1,
                    "task_id": task_id,
                },
            ],
        )

        flexmock(KojiHelper).should_receive("get_latest_stable_nvr").with_args(
            package_name,
            target,
        ).and_return(None)

        flexmock(KojiHelper).should_receive("get_build_info").with_args(nvr).and_return(
            {
                "name": package_name,
                "nvr": nvr,
                "build_id": build_id,
                "state": 1,
                "task_id": task_id,
            }
        )

    return _setup


@pytest.fixture
def tag_build_in_sidetag_koji_mocks():
    """Fixture factory for tagging a build into Koji sidetag mocks."""

    def _setup(targets: list[dict[str, str]]):

        for target in targets:
            sidetag_group_name = target["group"]
            target_branch = target["branch"]
            sidetag_koji_name = target["sidetag"]
            package_name = target["package_name"]
            nvr = target["nvr"]
            task_id = target["task_id"]

            sidetag_group = flexmock(name=sidetag_group_name)
            flexmock(SidetagGroupModel).should_receive("get_or_create").with_args(
                sidetag_group_name,
            ).and_return(sidetag_group)
            flexmock(KojiHelper).should_receive("get_tag_info").with_args(
                sidetag_koji_name,
            ).and_return(flexmock())

            flexmock(SidetagModel).should_receive("get_or_create_for_updating").with_args(
                sidetag_group_name,
                target_branch,
            ).and_return(flexmock(koji_name=sidetag_koji_name, target=target_branch))

            flexmock(KojiHelper).should_receive("get_latest_stable_nvr").with_args(
                package_name,
                target_branch,
            ).and_return(nvr)

            flexmock(KojiHelper).should_receive("tag_build").with_args(
                nvr,
                sidetag_koji_name,
            ).and_return(task_id).once()

    return _setup


@pytest.fixture
def koji_tag_request_mocks():
    """Fixture factory for one Koji tag request and its target requests."""

    def _setup(targets: list[dict[str, str]]):
        tag_request_group = flexmock()

        flexmock(KojiTagRequestGroupModel).should_receive("create").and_return(
            tag_request_group,
        ).once()

        for target in targets:
            flexmock(KojiTagRequestTargetModel).should_receive("create").with_args(
                task_id=target["task_id"],
                web_url=str,
                target=target["branch"],
                sidetag=target["sidetag"],
                nvr=target["nvr"],
                koji_tag_request_group=tag_request_group,
            ).and_return().once()

    return _setup


@pytest.fixture
def untracked_koji_build_completed_event_db_mocks():
    """
    Fixture factory for Koji target model mocks of a completed Koji build previously
    untracked by Packit. Used by Bodhi update tests where the job is based on
    a completed Koji build event.
    """

    def _setup(commit_sha: str):
        # mock the model representing one Koji build for a particular target (branch)
        run_model_flexmock = flexmock()
        flexmock(KojiBuildTargetModel).should_receive("get_by_task_id").with_args(
            task_id=79721403,
        ).and_return(None)

        flexmock(KojiBuildTargetModel).should_receive("create").with_args(
            build_id="1864700",
            commit_sha=commit_sha,
            web_url="https://koji.fedoraproject.org/koji/taskinfo?taskID=79721403",
            target="noarch",
            status="COMPLETE",
            run_model=run_model_flexmock,
        ).and_return(flexmock(get_project_event_object=lambda: run_model_flexmock))

    return _setup


@pytest.fixture
def bodhi_update_pagure_project():
    """Fixture factory for pagure project mocks in bodhi update tests.
    Can be used for both regular and sidetag bodhi updates."""

    def _setup(package_name: str, project_url: str, target_branch: str, packit_yaml: str):
        pr_mock = (
            flexmock(target_branch=target_branch)
            .should_receive("comment")
            .with_args(
                "The task was accepted. You can check the recent Bodhi update submissions "
                "of Packit in [Packit dashboard](/jobs/bodhi-updates). "
                "You can also check the recent Bodhi update activity of `packit` in "
                "[the Bodhi interface](https://bodhi.fedoraproject.org/users/packit)."
                f"{DistgitAnnouncement.get_comment_footer_with_announcement_if_present()}",
            )
            .mock()
        )

        pagure_service = flexmock()
        pagure_service.should_receive("get_project").and_return(flexmock(default_branch="main"))

        pagure_project = flexmock(
            PagureProject,
            full_repo_name=f"rpms/{package_name}",
            get_web_url=lambda: project_url,
            default_branch="main",
            get_pr=lambda id: pr_mock,
        )
        pagure_project.service = pagure_service

        pagure_project.should_receive("get_files").with_args(
            ref="main",
            filter_regex=r".+\.spec$",
        ).and_return([f"{package_name}.spec"])
        pagure_project.should_receive("get_file_content").with_args(
            path=".packit.yaml",
            ref="main",
            headers=dict,
        ).and_return(packit_yaml)
        pagure_project.should_receive("get_files").with_args(
            ref="main",
            recursive=False,
        ).and_return([f"{package_name}.spec", ".packit.yaml"])

        # Mock for ServiceConfig.get_project (used by sidetag handler)
        project_mock = flexmock(
            repo=package_name,
            namespace="rpms",
            full_repo_name=f"rpms/{package_name}",
            get_pr=lambda id: pr_mock,
            is_private=lambda: False,
            default_branch="main",
            get_file_content=lambda path, ref, headers: packit_yaml,
            get_files=lambda ref, recursive=False, filter_regex=None: (
                [f"{package_name}.spec"]
                if filter_regex
                else [f"{package_name}.spec", ".packit.yaml"]
            ),
        )
        project_mock.service = pagure_service
        flexmock(ServiceConfig).should_receive("get_project").and_return(project_mock)

        return pagure_project

    return _setup


@pytest.fixture
def distgit_forgejo_project():
    """
    Fixture factory for Forgejo dist-git project mocks in Bodhi update and Koji build tests.
    """

    def _setup(
        package_name: str,
        package_namespace: str,
        target_branch: str,
        packit_yaml: str,
        comment_on_pr: bool = False,
        comment_body: Optional[str] = None,
    ):
        forgejo_service = flexmock()
        forgejo_service.should_receive("get_project").and_return(flexmock(default_branch="main"))

        project_mock = flexmock(
            repo=package_name,
            namespace=package_namespace,
            full_repo_name=f"{package_namespace}/{package_name}",
            is_private=lambda: False,
            default_branch="main",
            get_file_content=lambda path, ref, headers: packit_yaml,
            get_files=lambda ref, recursive=False, filter_regex=None: (
                [f"{package_name}.spec"]
                if filter_regex
                else [f"{package_name}.spec", ".packit.yaml"]
            ),
        )

        if comment_on_pr:
            pr_mock = (
                flexmock(target_branch=target_branch)
                .should_receive("comment")
                .with_args(comment_body)
                .mock()
            )
            comment_mock = flexmock()
            comment_mock.should_receive("add_reaction").with_args("eyes").once()
            pr_mock.should_receive("get_comment").and_return(
                comment_mock,
            )

            project_mock.should_receive("get_pr").and_return(pr_mock).at_least().once()

        else:
            project_mock.should_receive("get_pr").never()

        project_mock.service = forgejo_service

        project_urls = [
            f"https://forgejo-src.stg.fedoraproject.org/{package_namespace}/{package_name}",
            f"https://src.fedoraproject.org/{package_namespace}/{package_name}",
        ]

        def get_forgejo_project(
            *,
            url: str,
            required: bool = True,
            get_project_kwargs: Optional[dict] = None,
        ):
            assert url in project_urls
            return project_mock

        flexmock(ServiceConfig).should_receive("get_project").replace_with(get_forgejo_project)

        return project_mock

    return _setup


@pytest.fixture
def issue_repository():
    """
    Fixture factory for an issue repository used by Koji build and Bodhi update tests.
    """

    def _setup(
        comment_title: str,
        project_url: str = "https://github.com/namespace/project",
    ):
        issue_id = 3
        issue_url = f"{project_url}/issues/{issue_id}"

        issue_project_mock = flexmock(has_issues=True)
        issue_project_mock.should_receive("get_issue_list").and_return(
            [
                flexmock(
                    id=issue_id,
                    title=comment_title,
                    url=issue_url,
                    get_comments=lambda *args, **kwargs: [],
                )
                .should_receive("comment")
                .once()
                .mock(),
            ],
        ).once()
        issue_project_mock.should_receive("create_issue").times(0)

        flexmock(ServiceConfig).should_receive("get_project").with_args(url=project_url).and_return(
            issue_project_mock
        )

    return _setup
