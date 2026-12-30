"""Screen and ScreenScheme declarations (company-managed only)."""

from __future__ import annotations

from dataclasses import dataclass, field

from stint.fields import CustomField

ScreenFieldRef = str | CustomField

IMPLICIT_SCREEN_TAB = "Fields"


@dataclass
class ScreenTab:
    """One named tab on a Jira screen.

    ``fields`` is the ordered list of system field names and declared
    custom fields that belong on this tab.
    """

    name: str
    fields: list[ScreenFieldRef] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("ScreenTab requires a non-empty name")


@dataclass
class Screen:
    """A single Jira screen: an ordered list of system fields and custom fields.

    Strings are system field names (``"Summary"``, ``"Description"``, etc.).
    CustomField instances are the declared custom fields from ``stint.fields``.

    ``fields=`` is the single-tab form. stint maps that list onto one implicit
    tab named ``Fields``, and onto Jira's default tab when a live screen has
    no tab with that name. ``tabs=`` declares named tabs; a field belongs to
    the tab that lists it.
    """

    alias: str
    name: str
    fields: list[ScreenFieldRef] = field(default_factory=list)
    description: str = ""
    tabs: list[ScreenTab] = field(default_factory=list)
    # Module that created this Screen (recorded by Registry.register_screen
    # via frame inspection); scoped autogenerate uses it to keep
    # declared-but-unreferenced screens in scope (M5).
    _declared_module: str = field(default="", repr=False, compare=False)
    _explicit_tabs: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.alias:
            raise ValueError("Screen requires a non-empty alias")
        if not self.name:
            raise ValueError("Screen requires a non-empty name")
        if self.tabs and self.fields:
            raise ValueError(f"Screen {self.alias!r} accepts fields= or tabs=, not both")
        if self.tabs:
            self._explicit_tabs = True
            seen_tabs: set[str] = set()
            flattened: list[ScreenFieldRef] = []
            seen_fields: set[str] = set()
            for tab in self.tabs:
                if tab.name in seen_tabs:
                    raise ValueError(f"Screen {self.alias!r} declares tab {tab.name!r} more than once")
                seen_tabs.add(tab.name)
                for ref in tab.fields:
                    key = ref.alias if isinstance(ref, CustomField) else str(ref)
                    if key in seen_fields:
                        raise ValueError(f"Screen {self.alias!r} lists field {key!r} on more than one tab")
                    seen_fields.add(key)
                    flattened.append(ref)
            self.fields = flattened
        else:
            self._explicit_tabs = False
            self.tabs = [ScreenTab(name=IMPLICIT_SCREEN_TAB, fields=list(self.fields))]
        from stint.registry import registry

        registry.register_screen(self)


@dataclass
class ScreenScheme:
    """A Jira screen scheme: maps Create/Edit/View operations to screens."""

    alias: str
    name: str
    create: Screen
    edit: Screen
    view: Screen
    description: str = ""
    # Declaring module for scoped autogenerate (see Screen._declared_module).
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.alias:
            raise ValueError("ScreenScheme requires a non-empty alias")
        if not self.name:
            raise ValueError("ScreenScheme requires a non-empty name")
        from stint.registry import registry

        registry.register_screen_scheme(self)
