"""Convert custom-field context defaults between Jira beans and Python values."""

from __future__ import annotations

from typing import Any


def default_type_for_field(type_id: str) -> str | None:
    """Jira default-value ``type`` for a custom-field type id, or None."""
    suffix = type_id.rsplit(":", 1)[-1] if type_id else ""
    return {
        "select": "option.single",
        "radiobuttons": "option.single",
        "multiselect": "option.multiple",
        "multicheckboxes": "option.multiple",
        "cascadingselect": "option.cascading",
        "textfield": "textfield",
        "textarea": "textarea",
        "readonlyfield": "readonly",
        "float": "float",
        "datepicker": "datepicker",
        "datetime": "datetimepicker",
        "url": "url",
        "labels": "labels",
        "userpicker": "single.user.select",
        "multiuserpicker": "multi.user.select",
        "grouppicker": "grouppicker.single",
        "multigrouppicker": "grouppicker.multiple",
        "project": "project",
        "version": "version.single",
        "multiversion": "version.multiple",
    }.get(suffix)


def parse_default_value(
    bean: dict[str, Any] | None,
    *,
    options: dict[str, str] | None = None,
    child_options: dict[str, dict[str, str]] | None = None,
) -> Any:
    """Turn one Jira default-value bean into the Python value stint compares."""
    if not bean:
        return None
    kind = str(bean.get("type") or "")
    options = options or {}
    child_options = child_options or {}
    id_to_option = {option_id: value for value, option_id in options.items()}
    if kind == "option.single":
        option_id = bean.get("optionId")
        if option_id in (None, ""):
            return None
        return id_to_option.get(str(option_id), str(option_id))
    if kind == "option.multiple":
        ids = bean.get("optionIds") or bean.get("optionsIds") or []
        return [id_to_option.get(str(option_id), str(option_id)) for option_id in ids]
    if kind == "option.cascading":
        parent_id = bean.get("optionId")
        child_id = bean.get("cascadingOptionId")
        if parent_id in (None, ""):
            return None
        parent = id_to_option.get(str(parent_id), str(parent_id))
        if child_id in (None, ""):
            return (parent, None)
        child_map = {option_id: value for value, option_id in child_options.get(parent, {}).items()}
        return (parent, child_map.get(str(child_id), str(child_id)))
    if kind in {"textfield", "textarea", "readonly", "url", "datepicker", "datetimepicker"}:
        for key in ("text", "url", "date", "dateTime"):
            if bean.get(key) not in (None, ""):
                return bean.get(key)
        return None
    if kind == "float":
        return bean.get("number")
    if kind == "labels":
        return list(bean.get("labels") or [])
    if kind in {"single.user.select", "grouppicker.single", "project", "version.single"}:
        for key in ("accountId", "groupId", "projectId", "versionId"):
            if bean.get(key) not in (None, ""):
                return str(bean.get(key))
        return None
    if kind in {"multi.user.select", "grouppicker.multiple", "version.multiple"}:
        for key in ("accountIds", "groupIds", "versionIds"):
            if key in bean:
                return [str(item) for item in bean.get(key) or []]
        return None
    return None


def build_default_bean(
    *,
    type_id: str,
    context_id: str,
    value: Any,
    options: dict[str, str],
    child_options: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Build the PUT body entry for one context default."""
    kind = default_type_for_field(type_id)
    if kind is None:
        raise ValueError(f"no default-value type for field type {type_id!r}")
    bean: dict[str, Any] = {"contextId": str(context_id), "type": kind}
    if value is None:
        return bean
    if kind == "option.single":
        option_id = options.get(str(value))
        if not option_id:
            raise ValueError(f"default option {value!r} is not in this context")
        bean["optionId"] = option_id
        return bean
    if kind == "option.multiple":
        ids = []
        for item in value:
            option_id = options.get(str(item))
            if not option_id:
                raise ValueError(f"default option {item!r} is not in this context")
            ids.append(option_id)
        bean["optionIds"] = ids
        return bean
    if kind == "option.cascading":
        parent, child = value if isinstance(value, tuple) else (value, None)
        parent_id = options.get(str(parent))
        if not parent_id:
            raise ValueError(f"default parent option {parent!r} is not in this context")
        bean["optionId"] = parent_id
        if child is not None:
            child_id = child_options.get(str(parent), {}).get(str(child))
            if not child_id:
                raise ValueError(f"default child option {child!r} is not under {parent!r}")
            bean["cascadingOptionId"] = child_id
        return bean
    if kind in {"textfield", "textarea", "readonly"}:
        bean["text"] = str(value)
        return bean
    if kind == "url":
        bean["url"] = str(value)
        return bean
    if kind == "float":
        bean["number"] = value
        return bean
    if kind == "datepicker":
        bean["date"] = str(value)
        return bean
    if kind == "datetimepicker":
        bean["dateTime"] = str(value)
        return bean
    if kind == "labels":
        bean["labels"] = list(value)
        return bean
    if kind == "single.user.select":
        bean["accountId"] = str(value)
        return bean
    if kind == "multi.user.select":
        bean["accountIds"] = [str(item) for item in value]
        return bean
    if kind == "grouppicker.single":
        bean["groupId"] = str(value)
        return bean
    if kind == "grouppicker.multiple":
        bean["groupIds"] = [str(item) for item in value]
        return bean
    if kind == "project":
        bean["projectId"] = str(value)
        return bean
    if kind == "version.single":
        bean["versionId"] = str(value)
        return bean
    if kind == "version.multiple":
        bean["versionIds"] = [str(item) for item in value]
        return bean
    return bean


def defaults_equal(left: Any, right: Any) -> bool:
    """Compare declared and live defaults, treating tuples and lists alike."""
    if isinstance(left, tuple):
        left = list(left)
    if isinstance(right, tuple):
        right = list(right)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(defaults_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right
