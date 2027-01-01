"""stint - declarative schema-as-code and ORM for work-management systems.

Two planes, the same way SQLAlchemy + Alembic is two tools:

- **Schema plane**: declare projects, issue types, and custom fields as
  Pydantic models (``stint.schema`` + ``stint.fields``), validate them
  offline, diff them against a live Jira Cloud tenant, and apply the diff
  through Alembic-style migrations (``stint.migrations``). Company-managed
  projects are the primary path; team-managed projects are the experimental
  opt-in dialect (``jira_cloud_tmp``).
- **Data plane**: insert, update, query, and transition issues through the
  same model classes (``stint.query``), compiled to Jira REST and JQL.

The dialect protocol (``stint.dialects.base``) is the extension point for
additional backends.
"""

from stint import migrations
from stint.audit import ControlFieldAuditReport, ControlFieldWrite
from stint.client.auth import APITokenAuth, BasicAuth, PATAuth
from stint.engine import Engine, TmpEngine, create_engine, create_tmp_engine
from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ConflictError,
    ControlFieldViolationError,
    NotFoundError,
    PartialCommitError,
    PermissionError,
    ReflectionError,
    RegistryError,
    StateFileCorruptError,
    StateFileError,
    StateFileWriteError,
    StintError,
    TransitionError,
    TransportError,
    UnsupportedTMPOpError,
)
from stint.fields import (
    CascadingSelectField,
    CheckboxesField,
    CustomField,
    DateField,
    DateTimeField,
    FieldContext,
    GroupField,
    LabelsField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    NumberField,
    ProjectPickerField,
    RadioButtonsField,
    ReadOnlyField,
    SelectField,
    TextAreaField,
    TextField,
    URLField,
    UserField,
    VersionField,
    plugin_field_type,
)
from stint.migrations import Migration, MigrationContext, get_context, load_migrations, op
from stint.query import AsyncSession, CommitResult, Session, adf, and_, not_, or_, select
from stint.registry import registry
from stint.schema import FieldConfiguration, IssueType, Project, Screen, ScreenScheme, ScreenTab
from stint.schema.automation import AutomationRule, AutomationRuleScheme, ControlFieldGuard
from stint.schema.automation_builders import (
    Comment,
    EditIssue,
    FieldChanged,
    Id,
    IfBlock,
    InitiatorNotIn,
    SetField,
    Smart,
)
from stint.schema.components import Component, ComponentReplacement, Version, VersionReplacement
from stint.schema.issuetype import TimeTracking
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
from stint.schema.roles import Group, Role, RoleReplacement, User
from stint.schema.security import SecurityLevel, SecurityLevelMember, SecurityScheme
from stint.schema.workflows import Permission, Status, Transition, Workflow, WorkflowScheme
from stint.state import (
    CustomFieldSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    StateFile,
)
from stint.validate import validate, validate_or_raise

__version__ = "0.41.2"

__all__ = [
    "APITokenAuth",
    "AllWatchers",
    "ApplicationRole",
    "Assignee",
    "AsyncSession",
    "AuthenticationError",
    "AutomationRule",
    "AutomationRuleScheme",
    "BadRequestError",
    "BasicAuth",
    "CascadingSelectField",
    "CheckboxesField",
    "Comment",
    "CommitResult",
    "Component",
    "ComponentLead",
    "ComponentReplacement",
    "ConfigurationError",
    "ConflictError",
    "ControlFieldAuditReport",
    "ControlFieldGuard",
    "ControlFieldViolationError",
    "ControlFieldWrite",
    "CurrentAssignee",
    "CurrentUser",
    "CustomField",
    "CustomFieldSnapshot",
    "DateField",
    "DateTimeField",
    "EditIssue",
    "Engine",
    "FieldChanged",
    "FieldConfiguration",
    "FieldContext",
    "Group",
    "GroupField",
    "Id",
    "IfBlock",
    "InitiatorNotIn",
    "IssueType",
    "LabelsField",
    "Migration",
    "MigrationContext",
    "MultiGroupField",
    "MultiSelectField",
    "MultiUserField",
    "MultiVersionField",
    "NotFoundError",
    "NotificationScheme",
    "NumberField",
    "PATAuth",
    "PartialCommitError",
    "Permission",
    "PermissionError",
    "PermissionScheme",
    "Priority",
    "Project",
    "ProjectLead",
    "ProjectPickerField",
    "ProjectRole",
    "RadioButtonsField",
    "ReadOnlyField",
    "ReflectionError",
    "RegistryError",
    "Reporter",
    "Resolution",
    "Role",
    "RoleReplacement",
    "Screen",
    "ScreenScheme",
    "ScreenTab",
    "SecurityLevel",
    "SecurityLevelMember",
    "SecurityLevelMemberSnapshot",
    "SecurityLevelSnapshot",
    "SecurityScheme",
    "SecuritySchemeSnapshot",
    "SelectField",
    "ServerInfoSnapshot",
    "Session",
    "SetField",
    "Smart",
    "Snapshot",
    "StateFile",
    "StateFileCorruptError",
    "StateFileError",
    "StateFileWriteError",
    "Status",
    "StintError",
    "TextAreaField",
    "TextField",
    "TimeTracking",
    "TmpEngine",
    "Transition",
    "TransitionError",
    "TransportError",
    "URLField",
    "UnsupportedTMPOpError",
    "User",
    "UserField",
    "Version",
    "VersionField",
    "VersionReplacement",
    "Workflow",
    "WorkflowScheme",
    "adf",
    "and_",
    "create_engine",
    "create_tmp_engine",
    "get_context",
    "load_migrations",
    "migrations",
    "not_",
    "op",
    "or_",
    "plugin_field_type",
    "registry",
    "select",
    "validate",
    "validate_or_raise",
]


# Issue Security Scheme Declarations
# ``SecurityLevel``/``SecurityLevelMember``/``SecurityScheme`` now come from
# the schema plane (``stint.schema.security``); read your declaration data there.
# The snapshot types (suffixed "Snapshot") stay in ``stint.state`` and represent
# reflected state from Jira.
