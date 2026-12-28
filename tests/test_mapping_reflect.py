"""Mapping endpoints: one paginated listing per endpoint, grouped by scheme."""

from __future__ import annotations

import httpx
import pytest
import respx

from stint.dialects.jira.cloud.security import _security_member_snapshot
from stint.exceptions import ReflectionError
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import CLOUD_ROOT, _cloud_engine, _paginated_security_schemes, _stub_empty_admin
from tests.test_dialect import _paginated as _dialect_paginated


def test_security_member_snapshot_tolerates_non_object_holder():
    member_id, snapshot = _security_member_snapshot({"id": "m1", "holder": "nope"}, 0)
    assert member_id == "m1"
    assert snapshot.type == "unknown"
    missing_id, _ = _security_member_snapshot({"holder": {"type": "reporter"}}, 3)
    assert missing_id == "idx-3"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_groups_issuetype_scheme_mappings_from_one_call():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuetypescheme").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {"id": "10", "name": "A", "description": "", "defaultIssueTypeId": "1"},
                    {"id": "20", "name": "B", "description": "", "defaultIssueTypeId": "2"},
                ]
            ),
        )
    )
    mapping = respx.get(f"{CLOUD_ROOT}/issuetypescheme/mapping").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {"issueTypeSchemeId": "10", "issueTypeId": "1"},
                    {"issueTypeSchemeId": "20", "issueTypeId": "2"},
                    {"issueTypeSchemeId": "10", "issueTypeId": "3"},
                    {"issueTypeSchemeId": "", "issueTypeId": "9"},
                    {"issueTypeSchemeId": "10", "issueTypeId": ""},
                    {"issueTypeSchemeId": "99", "issueTypeId": "8"},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert mapping.call_count == 1
    assert "issueTypeSchemeId" not in str(mapping.calls[0].request.url)
    assert snap.issuetype_schemes["10"].issuetype_ids == ("1", "3")
    assert snap.issuetype_schemes["20"].issuetype_ids == ("2",)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_groups_itss_and_fcs_mappings_from_one_call():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuetypescreenscheme").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {"id": "30", "name": "ITSS A", "description": ""},
                    {"id": "31", "name": "ITSS B", "description": ""},
                ]
            ),
        )
    )
    itss_mapping = respx.get(f"{CLOUD_ROOT}/issuetypescreenscheme/mapping").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {"issueTypeScreenSchemeId": "30", "issueTypeId": "default", "screenSchemeId": "1"},
                    {"issueTypeScreenSchemeId": "31", "issueTypeId": "10001", "screenSchemeId": "2"},
                    {"issueTypeId": "10002", "screenSchemeId": "3"},
                    {"issueTypeScreenSchemeId": "99", "issueTypeId": "10003", "screenSchemeId": "4"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/fieldconfigurationscheme").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {"id": "40", "name": "FCS A", "description": ""},
                    {"id": "41", "name": "FCS B", "description": ""},
                ]
            ),
        )
    )
    fcs_mapping = respx.get(f"{CLOUD_ROOT}/fieldconfigurationscheme/mapping").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {
                        "fieldConfigurationSchemeId": "40",
                        "issueTypeId": "default",
                        "fieldConfigurationId": "5",
                    },
                    {
                        "fieldConfigurationSchemeId": "41",
                        "issueTypeId": "10001",
                        "fieldConfigurationId": "6",
                    },
                    {"issueTypeId": "10002", "fieldConfigurationId": "7"},
                    {
                        "fieldConfigurationSchemeId": "99",
                        "issueTypeId": "10003",
                        "fieldConfigurationId": "8",
                    },
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert itss_mapping.call_count == 1
    assert fcs_mapping.call_count == 1
    assert "issueTypeScreenSchemeId" not in str(itss_mapping.calls[0].request.url)
    assert "fieldConfigurationSchemeId" not in str(fcs_mapping.calls[0].request.url)
    assert [m.screen_scheme_id for m in snap.issuetype_screen_schemes["30"].mappings] == ["1"]
    assert [m.screen_scheme_id for m in snap.issuetype_screen_schemes["31"].mappings] == ["2"]
    assert [m.field_configuration_id for m in snap.field_configuration_schemes["40"].mappings] == ["5"]
    assert [m.field_configuration_id for m in snap.field_configuration_schemes["41"].mappings] == ["6"]


@pytest.mark.asyncio
@respx.mock
async def test_reflect_security_members_once_per_scheme():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes([{"id": 10000, "name": "Sec", "description": ""}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [
                    {
                        "id": 10021,
                        "name": "Inline",
                        "description": "",
                        "isDefault": True,
                        "members": [{"id": 1, "holder": {"type": "user", "parameter": "acct-1"}}],
                    },
                    {"id": 10022, "name": "Fetched A", "description": "", "isDefault": False},
                    {"id": 10023, "name": "Fetched B", "description": "", "isDefault": False, "members": []},
                ],
            },
        )
    )
    members = respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(
            200,
            json=_dialect_paginated(
                [
                    {
                        "id": 2,
                        "issueSecurityLevelId": "10022",
                        "holder": {"type": "group", "parameter": "admins"},
                    },
                    {
                        "id": 3,
                        "issueSecurityLevelId": "10023",
                        "holder": {"type": "user", "parameter": "acct-2"},
                    },
                    {
                        "id": 4,
                        "issueSecurityLevelId": "10021",
                        "holder": {"type": "user", "parameter": "ignored"},
                    },
                    {"holder": {"type": "reporter"}},
                    {"id": 5, "issueSecurityLevelId": "10022"},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert members.call_count == 1
    url = str(members.calls[0].request.url)
    assert "schemeId=10000" in url
    assert "levelId=" not in url
    levels = {level.id: level for level in snap.security_schemes["10000"].levels}
    assert [m.parameter for m in levels["10021"].members] == ["acct-1"]
    assert [m.parameter for m in levels["10022"].members] == ["admins", ""]
    assert [m.parameter for m in levels["10023"].members] == ["acct-2"]


@pytest.mark.asyncio
@respx.mock
async def test_scheme_member_listing_rejects_non_object_rows():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/issuesecurityschemes/level/member").mock(
            return_value=httpx.Response(200, json=_paginated(["bad"]))
        )
        with pytest.raises(ReflectionError, match="non-object member"):
            await dialect._reflect_issue_security_scheme_members("1", fallback_level_ids={"2"})
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_scheme_member_listing_assigns_unscoped_rows_to_the_only_fallback_level():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/issuesecurityschemes/level/member").mock(
            return_value=httpx.Response(
                200,
                json=_paginated([{"id": 9, "holder": {"type": "user", "parameter": "acct-9"}}]),
            )
        )
        grouped = await dialect._reflect_issue_security_scheme_members("1", fallback_level_ids={"2"})
        assert list(grouped["2"]) == ["9"]
        assert grouped["2"]["9"].parameter == "acct-9"
    finally:
        await _close(dialect)
