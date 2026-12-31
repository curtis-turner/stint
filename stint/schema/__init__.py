"""Schema-plane declarative classes.

Re-exports the public API surface. Users import from `stint`, which re-exports
from here.
"""

from stint.schema.components import Component, ComponentReplacement, Version, VersionReplacement
from stint.schema.field_config import FieldConfiguration
from stint.schema.issuetype import IssueType
from stint.schema.notifications import (
    AllWatchers,
    ComponentLead,
    CurrentAssignee,
    CurrentUser,
    NotificationScheme,
)
from stint.schema.permissions import (
    ApplicationRole,
    Assignee,
    PermissionScheme,
    ProjectLead,
    ProjectRole,
    Reporter,
)
from stint.schema.priorities import Priority, Resolution
from stint.schema.project import Project
from stint.schema.roles import Group, User
from stint.schema.screen import Screen, ScreenScheme, ScreenTab
from stint.schema.workflows import Permission, Status, Transition, Workflow, WorkflowScheme

__all__ = [
    "AllWatchers",
    "ApplicationRole",
    "Assignee",
    "Component",
    "ComponentLead",
    "ComponentReplacement",
    "CurrentAssignee",
    "CurrentUser",
    "FieldConfiguration",
    "Group",
    "IssueType",
    "NotificationScheme",
    "Permission",
    "PermissionScheme",
    "Priority",
    "Project",
    "ProjectLead",
    "ProjectRole",
    "Reporter",
    "Resolution",
    "Screen",
    "ScreenScheme",
    "ScreenTab",
    "Status",
    "Transition",
    "User",
    "Version",
    "VersionReplacement",
    "Workflow",
    "WorkflowScheme",
]
