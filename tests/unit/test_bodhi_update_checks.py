# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

import pytest
from flexmock import flexmock
from packit.config import (
    CommonPackageConfig,
    JobConfig,
    JobConfigTriggerType,
    JobType,
    PackageConfig,
)

from packit_service.constants import KojiBuildState
from packit_service.worker.checker.bodhi import (
    HasIssueCommenterRetriggeringPermissions,
    IsAuthorAPackager,
    IsKojiBuildCompleteAndBranchConfiguredCheckService,
)
from packit_service.worker.mixin import PackitAPIWithDownstreamMixin


@pytest.mark.parametrize(
    "event_type, has_write_access, result",
    [
        pytest.param(
            "pagure.pr.Comment",
            True,
            True,
        ),
        pytest.param(
            "pagure.pr.Comment",
            False,
            False,
        ),
        pytest.param(
            "forgejo.pr.Comment",
            True,
            True,
        ),
        pytest.param(
            "forgejo.pr.Comment",
            False,
            False,
        ),
        pytest.param(
            "AnotherEvent",
            True,
            True,
        ),
    ],
)
def test_check_has_author_write_access(
    event_type: str,
    has_write_access: bool,
    result: bool,
):
    package_config = PackageConfig(
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
        jobs=[
            JobConfig(
                type=JobType.bodhi_update,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier="first",
                    ),
                },
            ),
        ],
    )
    job_config = JobConfig(
        type=JobType.bodhi_update,
        trigger=JobConfigTriggerType.pull_request,
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
    )
    data = {
        "event_type": event_type,
        "actor": "happy-packit-user",
        "pr_id": 123,
    }
    project = flexmock(
        has_write_access=lambda user: has_write_access,
        repo="playground-for-pencils",
    )

    checker = HasIssueCommenterRetriggeringPermissions(package_config, job_config, data)
    checker._project = project
    assert checker.pre_check() == result


@pytest.mark.parametrize(
    "event_type, author_name, is_packager, result",
    [
        pytest.param(
            "pagure.pr.Comment",
            "Bob",
            True,
            True,
        ),
        pytest.param(
            "pagure.pr.Comment",
            "Bob",
            False,
            False,
        ),
        pytest.param(
            "pagure.pr.Comment",
            None,
            False,
            True,
        ),
        pytest.param(
            "forgejo.pr.Comment",
            "Dave",
            True,
            True,
        ),
        pytest.param(
            "forgejo.pr.Comment",
            "Dave",
            False,
            False,
        ),
        pytest.param(
            "forgejo.pr.Comment",
            None,
            False,
            True,
        ),
    ],
)
def test_check_is_author_a_packager(
    event_type: str, author_name: str, is_packager: bool, result: bool
):
    package_config = PackageConfig(
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
        jobs=[
            JobConfig(
                type=JobType.bodhi_update,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier="first",
                    ),
                },
            ),
        ],
    )
    job_config = JobConfig(
        type=JobType.bodhi_update,
        trigger=JobConfigTriggerType.pull_request,
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
    )
    data = {
        "event_type": event_type,
        "actor": author_name,
        "pr_id": 123,
    }
    project = flexmock(
        repo="playground-for-pencils",
    )
    flexmock(PackitAPIWithDownstreamMixin).should_receive("is_packager").and_return(
        is_packager,
    )

    checker = IsAuthorAPackager(package_config, job_config, data)
    checker._project = project
    assert checker.pre_check() == result


@pytest.mark.parametrize(
    "event_type, koji_build_state, distgit_branch, result",
    [
        pytest.param(
            "forgejo.pr.Comment",
            KojiBuildState.complete,
            "f45",
            True,
            id="build_complete_and_branch_configured",
        ),
        pytest.param(
            "forgejo.pr.Comment", KojiBuildState.canceled, "f45", False, id="build_canceled"
        ),
        pytest.param(
            "AnotherEvent", KojiBuildState.building, "f45", True, id="not_comment_retrigger_event"
        ),
        pytest.param(
            "forgejo.pr.Comment",
            KojiBuildState.complete,
            "rawhide",
            False,
            id="branch_not_configured",
        ),
    ],
)
def test_check_is_koji_build_complete_and_branch_configured_check_service(
    event_type: str,
    koji_build_state: KojiBuildState,
    distgit_branch: str,
    result: bool,
):
    KOJI_BUILD_STATE_NUMBERS = {
        KojiBuildState.building: 0,
        KojiBuildState.complete: 1,
        KojiBuildState.deleted: 2,
        KojiBuildState.failed: 3,
        KojiBuildState.canceled: 4,
    }

    package_config = PackageConfig(
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
        jobs=[
            JobConfig(
                type=JobType.bodhi_update,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        identifier="first",
                    ),
                },
            ),
        ],
    )
    job_config = JobConfig(
        type=JobType.bodhi_update,
        trigger=JobConfigTriggerType.pull_request,
        packages={
            "package": CommonPackageConfig(
                identifier="first",
            ),
        },
    )
    data = {
        "event_type": event_type,
        "actor": "happy-packit-user",
        "pr_id": 123,
    }

    pr_mock = flexmock(target_branch=distgit_branch)

    project = flexmock(
        repo="packit",
        get_pr=lambda _: pr_mock,
    )

    checker = IsKojiBuildCompleteAndBranchConfiguredCheckService(package_config, job_config, data)
    checker._project = project

    checker._build = {
        "nvr": "packit-1.0-1.fc40",
        "build_id": 1,
        "state": KOJI_BUILD_STATE_NUMBERS[koji_build_state],
        "task_id": 123,
    }

    assert checker.pre_check() == result
