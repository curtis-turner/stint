"""Custom fields, field configurations, and Field Schemes."""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any, TypeVar

from stint.dialects.jira import common
from stint.dialects.jira.cloud._base import CloudDialectBase
from stint.dialects.jira.cloud._helpers import (
    _TOLERABLE_PARAMETER_ERROR_FRAGMENTS,
    _as_api_int,
    _body,
    _expect_id,
    _failed_field_rows,
    _field_scheme_batches,
    _field_scheme_required,
    _is_retired_field_configuration_error,
    _maybe_wrap_retired_field_configuration,
    _transport_body,
    _unassociated_fields_as_hidden,
)
from stint.dialects.jira.cloud.field_defaults import (
    build_default_bean,
    parse_default_value,
)
from stint.dialects.jira.cloud.reflect_scope import ReflectionScope
from stint.exceptions import (
    BadRequestError,
    ConfigurationError,
    NotFoundError,
    PermissionError,
    ReflectionError,
    TransportError,
)
from stint.state.snapshot import (
    CustomFieldContextSnapshot,
    CustomFieldSnapshot,
    FieldConfigurationItemSnapshot,
    FieldConfigurationSchemeSnapshot,
    FieldConfigurationSnapshot,
)

_T = TypeVar("_T")

# Cloud DELETE /field/{id} answers 303 with a task bean. Poll until the
# field is actually gone; treating 303 as success left the field visible.
_FIELD_DELETE_POLL_TIMEOUT = 60.0
_FIELD_DELETE_POLL_DELAY = 0.5
_FIELD_DELETE_IN_PROGRESS = frozenset({"ENQUEUED", "RUNNING", "CANCEL_REQUESTED"})
_FIELD_DELETE_FAILED = frozenset({"FAILED", "CANCELLED", "KILLED", "ERROR", "DEAD"})


def _warn_skipped_404_field_scheme_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a field-scheme field listing 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


def _warn_skipped_404_custom_field_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a custom-field context or option read 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


def _warn_skipped_404_field_configuration_walks(kind: str, skipped: list[str]) -> None:
    """One summary when a classic field-configuration item listing 404s during reflect."""
    if not skipped:
        return
    shown = ", ".join(skipped[:3])
    more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
    warnings.warn(
        f"reflection skipped {len(skipped)} {kind} that returned 404: {shown}{more}",
        stacklevel=2,
    )


class FieldsV2Mixin(CloudDialectBase):
    """Mixin: Custom fields, field configurations, and Field Schemes."""

    # ── Field configuration API capability detection ─────────────────
    async def field_config_api(self, *, force: bool = False) -> str:
        """Return which field-configuration API this tenant speaks.

        ``v2`` means Field Schemes (``/config/fieldschemes``), ``v1`` means
        the classic field-configuration endpoints. Only *positive*
        determinations are cached on the dialect instance (H6): ``v2`` on a
        successful probe, and ``v1`` only when the server's answer itself
        indicates the new API is absent (404/400). Any other failure —
        timeouts, connection errors, exhaustion of 429/503 retries, auth —
        returns ``v1`` for this call *without caching*, so the next call
        re-probes instead of pinning a genuine v2 tenant to retired v1
        endpoints. Pass ``force=True`` to re-probe after a retired-API
        error (``_probe_after_retired_error``).

        A failed probe still falls back to ``v1`` rather than raising:
        tenants that predate the Field Schemes feature flag answer
        404/400 here, and a transient failure should not make every
        field-configuration read fail. If v1 has actually been retired,
        a create retries on v2 (see ``_retry_v2_after_retired``). A write
        that already holds a classic id refuses to reuse that id on
        Field Schemes (see ``_refuse_classic_id_replay``).
        """
        if self._field_config_api_cache is not None and not force:
            return self._field_config_api_cache
        try:
            await self.client.get_json(
                f"{self.api_root}/{self.FIELD_SCHEMES_SEGMENT}",
                params={"startAt": 0, "maxResults": 1},
            )
        except NotFoundError:
            # 404 = the tenant does not expose the Field Schemes API.
            version = self.FIELD_CONFIG_API_V1
            self._field_config_api_cache = version
        except BadRequestError:
            # A 400 from the probe itself is a server-side answer that
            # the API is not available here — cache v1 for this run.
            version = self.FIELD_CONFIG_API_V1
            self._field_config_api_cache = version
        except TransportError:
            # Transient/infra failure: answer v1 for this call only,
            # without caching, so the next call re-probes (H6).
            version = self.FIELD_CONFIG_API_V1
        except Exception:
            # Same rule: never cache on unexpected failures.
            version = self.FIELD_CONFIG_API_V1
        else:
            version = self.FIELD_CONFIG_API_V2
            self._field_config_api_cache = version
        return version

    async def _field_config_api_is_v2(self) -> bool:
        return await self.field_config_api() == self.FIELD_CONFIG_API_V2

    async def _v1_or_v2(self, v1: Callable[[], Awaitable[_T]], v2: Callable[[], Awaitable[_T]]) -> _T:
        """Run ``v2`` on Field Schemes tenants and ``v1`` on classic ones."""
        if await self._field_config_api_is_v2():
            return await v2()
        return await v1()

    async def observe_field_config_api(self) -> str:
        """Which field-configuration API this tenant answers, without guessing.

        ``v2`` is Field Schemes. ``v1`` is classic, and only when the server
        says the new API is absent (404 or 400). A 403 or a transport
        failure is ``unknown``: those are not evidence of the classic API.
        This probe does not cache. The write path keeps its own cache.
        """
        try:
            await self.client.get_json(
                f"{self.api_root}/{self.FIELD_SCHEMES_SEGMENT}",
                params={"startAt": 0, "maxResults": 1},
            )
        except NotFoundError:
            return self.FIELD_CONFIG_API_V1
        except BadRequestError:
            return self.FIELD_CONFIG_API_V1
        except TransportError:
            return "unknown"
        except PermissionError:
            return "unknown"
        except Exception:
            return "unknown"
        return self.FIELD_CONFIG_API_V2

    def _use_field_schemes(self) -> None:
        self._field_config_api_cache = self.FIELD_CONFIG_API_V2

    async def _probe_after_retired_error(self) -> bool:
        """Re-probe after the classic create endpoint rejects a write.

        Returns True when the tenant actually speaks Field Schemes, so the
        caller can retry there instead of surfacing the retirement error.
        """
        return await self.field_config_api(force=True) == self.FIELD_CONFIG_API_V2

    # ── Custom fields ────────────────────────────────────────────────
    async def _iter_custom_field_payloads(self) -> AsyncIterator[dict[str, Any]]:
        """Cloud: page ``GET /field/search`` (``type=custom``).

        The non-paginated ``GET /field`` returns only a subset of custom
        fields on Cloud (it omits fields not yet associated with a screen,
        including freshly created ones), so reflect missed fields stint had
        just created. The paginated field-search endpoint returns the full
        custom-field set and includes the ``schema`` needed for type
        detection. (#9)

        ``searcherKey`` is an *expandable* attribute (the OpenAPI lists it
        among ``expand`` options, next to ``key``/``lastUsed``/``screensCount``).
        Without listing it the listing never carries it, so every field
        reflected with an empty searcher and the diff re-emitted each declared
        searcher as a phantom update on every revision — even though Jira was
        in sync. The reflect request therefore expands ``searcherKey``.
        """
        async for entry in common.paginate(
            self.client,
            f"{self.api_root}/field/search",
            extra_params={"type": "custom", "expand": "searcherKey"},
        ):
            yield entry

    async def _reflect_custom_fields(self, scope: ReflectionScope | None = None) -> dict[str, CustomFieldSnapshot]:
        # Pagination completes first, then the per-field option fetches
        # (context listing + option pagination, two-plus GETs each) fan
        # out: the serial form dominated whole-tenant reflect (64.6 s of
        # a 96 s total on a 49-field tenant, 2026-12-04). A scoped run
        # fetches options only for state ids and declared names.
        payloads: list[dict[str, Any]] = []
        async for entry in self._iter_custom_field_payloads():
            if not common.is_custom_field(entry):
                continue
            payloads.append(entry)
        parsed = [common.parse_custom_field(entry) for entry in payloads]
        scoped = [cf for cf in parsed if scope is None or scope.includes_field(cf.id, cf.name)]
        # return_exceptions keeps one vanished field from failing the whole
        # reflect; any other error still raises. A 404 on the context listing
        # or on every remaining option read means the field disappeared after
        # the field listing.
        reflected = await asyncio.gather(
            *(self._reflect_field_contexts(cf.id, cf.type_id) for cf in scoped),
            return_exceptions=True,
        )
        contexts_by_id: dict[str, tuple[CustomFieldContextSnapshot, ...]] = {}
        skipped_fields: list[str] = []
        skipped_ids: set[str] = set()
        for cf, contexts in zip(scoped, reflected, strict=True):
            if isinstance(contexts, BaseException):
                if isinstance(contexts, NotFoundError):
                    skipped_fields.append(f"{cf.id} ({cf.name})" if cf.name else cf.id)
                    skipped_ids.add(cf.id)
                    continue
                raise contexts
            contexts_by_id[cf.id] = contexts
        _warn_skipped_404_custom_field_walks("custom field context or option read(s)", skipped_fields)
        result: dict[str, CustomFieldSnapshot] = {}
        for cf in parsed:
            if cf.id in skipped_ids:
                continue
            contexts = contexts_by_id.get(cf.id, ())
            if contexts:
                global_ctx = next((item for item in contexts if item.is_global), contexts[0])
                cf = CustomFieldSnapshot(
                    id=cf.id,
                    name=cf.name,
                    type_id=cf.type_id,
                    options=dict(global_ctx.options),
                    child_options={p: dict(c) for p, c in global_ctx.child_options.items()},
                    # The rebuilt snapshot must carry the parsed description:
                    # dropping it made every select-style field report "" and
                    # diff re-emit a description update forever (the
                    # bug_severity phantom). Same for searcher_key.
                    description=cf.description,
                    searcher_key=cf.searcher_key,
                    contexts=contexts,
                    default=global_ctx.default,
                )
            result[cf.id] = cf
        return result

    async def _reflect_field_options(self, field_id: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        """Cloud: option fetch goes through the global/default field context."""
        default_ctx_id = await self._default_context_id(field_id)
        if not default_ctx_id:
            return {}, {}
        return await self._reflect_context_options(field_id, default_ctx_id)

    async def _reflect_context_options(
        self, field_id: str, context_id: str
    ) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        opts: list[dict[str, Any]] = []
        async for opt in common.paginate(
            self.client,
            f"{self.api_root}/field/{field_id}/context/{context_id}/option",
        ):
            opts.append(opt)
        return common.parse_field_options(opts)

    async def _reflect_field_contexts(self, field_id: str, type_id: str) -> tuple[CustomFieldContextSnapshot, ...]:
        """Reflect every context on one field, with bindings, options, and defaults."""
        raw_contexts: list[dict[str, Any]] = []
        async for ctx in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context"):
            raw_contexts.append(ctx)
        if not raw_contexts:
            return ()
        project_maps = await self._context_project_maps(field_id)
        issue_maps = await self._context_issue_type_maps(field_id)
        defaults = await self._context_default_beans(field_id)
        select_style = common.is_select_style(type_id)
        snapshots: list[CustomFieldContextSnapshot] = []
        skipped_option_reads: list[str] = []
        for raw in raw_contexts:
            context_id = str(raw.get("id") or "")
            if not context_id:
                continue
            options: dict[str, str] = {}
            child_options: dict[str, dict[str, str]] = {}
            if select_style:
                try:
                    options, child_options = await self._reflect_context_options(field_id, context_id)
                except NotFoundError:
                    # The field or this context disappeared after the context
                    # listing. Skip the vanished context; other errors raise.
                    skipped_option_reads.append(f"{field_id}/{context_id}")
                    continue
            snapshots.append(
                CustomFieldContextSnapshot(
                    id=context_id,
                    name=str(raw.get("name") or ""),
                    description=str(raw.get("description") or ""),
                    is_global=raw.get("isGlobalContext") is True,
                    is_any_issue_type=raw.get("isAnyIssueType") is not False,
                    project_ids=tuple(project_maps.get(context_id, ())),
                    issue_type_ids=tuple(issue_maps.get(context_id, ())),
                    options=options,
                    child_options=child_options,
                    default=parse_default_value(
                        defaults.get(context_id),
                        options=options,
                        child_options=child_options,
                    ),
                )
            )
        if skipped_option_reads and not snapshots:
            raise NotFoundError(
                f"404 from {self.api_root}/field/{field_id}/context: listed contexts vanished during option reads"
            )
        _warn_skipped_404_custom_field_walks("custom field context option read(s)", skipped_option_reads)
        return tuple(snapshots)

    async def _context_project_maps(self, field_id: str) -> dict[str, tuple[str, ...]]:
        grouped: dict[str, list[str]] = {}
        try:
            async for entry in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context/projectmapping"):
                context_id = str(entry.get("contextId") or "")
                project_id = entry.get("projectId")
                if context_id and project_id is not None:
                    grouped.setdefault(context_id, []).append(str(project_id))
        except (NotFoundError, PermissionError, BadRequestError):
            return {}
        return {context_id: tuple(ids) for context_id, ids in grouped.items()}

    async def _context_issue_type_maps(self, field_id: str) -> dict[str, tuple[str, ...]]:
        grouped: dict[str, list[str]] = {}
        try:
            async for entry in common.paginate(
                self.client, f"{self.api_root}/field/{field_id}/context/issuetypemapping"
            ):
                context_id = str(entry.get("contextId") or "")
                if not context_id or entry.get("isAnyIssueType") is True:
                    continue
                issue_type_id = entry.get("issueTypeId")
                if issue_type_id is not None:
                    grouped.setdefault(context_id, []).append(str(issue_type_id))
        except (NotFoundError, PermissionError, BadRequestError):
            return {}
        return {context_id: tuple(ids) for context_id, ids in grouped.items()}

    async def _context_default_beans(self, field_id: str) -> dict[str, dict[str, Any]]:
        """Read per-context defaults. Prefer the replacement API, then the deprecated one."""
        beans = await self._read_default_values_v2(field_id)
        if beans is not None:
            return beans
        return await self._read_default_values_v1(field_id)

    async def _read_default_values_v2(self, field_id: str) -> dict[str, dict[str, Any]] | None:
        beans: dict[str, dict[str, Any]] = {}
        try:
            async for group in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context/defaultValues"):
                context_id = str(group.get("contextId") or "")
                entries = group.get("defaultValues") or []
                if not context_id or not isinstance(entries, list):
                    continue
                base = next(
                    (entry for entry in entries if isinstance(entry, dict) and entry.get("isAnyIssueType") is True),
                    None,
                )
                if base is None and entries and isinstance(entries[0], dict):
                    base = entries[0]
                value = (base or {}).get("value") if isinstance(base, dict) else None
                if isinstance(value, dict):
                    beans[context_id] = value
        except (NotFoundError, BadRequestError, PermissionError, TransportError):
            return None
        return beans

    async def _read_default_values_v1(self, field_id: str) -> dict[str, dict[str, Any]]:
        beans: dict[str, dict[str, Any]] = {}
        try:
            async for entry in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context/defaultValue"):
                context_id = str(entry.get("contextId") or "")
                if context_id:
                    beans[context_id] = entry
        except (NotFoundError, BadRequestError, PermissionError, TransportError):
            return {}
        return beans

    # ── Field configurations ─────────────────────────────────────────
    async def _reflect_field_configurations(self) -> dict[str, FieldConfigurationSnapshot]:
        async def v1() -> dict[str, FieldConfigurationSnapshot]:
            headers: list[Any] = []
            async for entry in common.paginate(self.client, f"{self.api_root}/fieldconfiguration"):
                headers.append(common.parse_field_configuration_header(entry))
            # return_exceptions keeps one vanished field configuration from
            # failing the whole reflect; any other error still raises. A 404
            # on the item listing means the configuration disappeared after
            # the configuration listing.
            items_list = await asyncio.gather(
                *(self._reflect_field_configuration_items(header.id) for header in headers),
                return_exceptions=True,
            )
            result: dict[str, FieldConfigurationSnapshot] = {}
            skipped_configurations: list[str] = []
            for header, items in zip(headers, items_list, strict=True):
                if isinstance(items, BaseException):
                    if isinstance(items, NotFoundError):
                        skipped_configurations.append(f"{header.id} ({header.name})" if header.name else header.id)
                        continue
                    raise items
                result[header.id] = FieldConfigurationSnapshot(
                    id=header.id,
                    name=header.name,
                    description=header.description,
                    items=items,
                )
            _warn_skipped_404_field_configuration_walks("field configuration item listing(s)", skipped_configurations)
            return result

        return await self._v1_or_v2(v1, self._reflect_field_schemes_as_configurations)

    async def _reflect_field_schemes_as_configurations(
        self,
    ) -> dict[str, FieldConfigurationSnapshot]:
        """Reflect v2 field schemes into the classic field-configuration shape.

        The higher layers (diff, autogen, state) still speak in terms of
        ``FieldConfiguration`` aliases. A v2 field scheme is the direct
        replacement for one classic field configuration, so the shape maps
        one-to-one. A field the scheme did not associate is recorded as
        hidden, which is how v2 expresses the classic ``isHidden`` flag.
        """
        headers: list[Any] = []
        async for entry in self._iter_field_scheme_payloads():
            headers.append(common.parse_field_configuration_header(entry))
        # return_exceptions keeps one vanished field scheme from failing the
        # whole reflect; any other error still raises. A 404 on the field
        # listing means the scheme disappeared after the scheme listing.
        items_list = await asyncio.gather(
            *(self._reflect_field_configuration_items(header.id) for header in headers),
            return_exceptions=True,
        )
        # A field scheme hides by omission. The classic model this snapshot
        # feeds treats every field as present unless flagged hidden, so the
        # fields the scheme did not associate are recorded as hidden. Without
        # that, a hide made in the UI is invisible and a dropped ``hidden``
        # entry cannot be re-associated. An empty registry means the lookup
        # failed; inventing a complement from nothing would hide every field.
        all_ids = await self._all_field_ids()
        result: dict[str, FieldConfigurationSnapshot] = {}
        skipped_schemes: list[str] = []
        for header, items in zip(headers, items_list, strict=True):
            if isinstance(items, BaseException):
                if isinstance(items, NotFoundError):
                    skipped_schemes.append(f"{header.id} ({header.name})" if header.name else header.id)
                    continue
                raise items
            if all_ids:
                items = _unassociated_fields_as_hidden(items, all_ids)
            result[header.id] = FieldConfigurationSnapshot(
                id=header.id,
                name=header.name,
                description=header.description,
                items=items,
            )
        _warn_skipped_404_field_scheme_walks("field scheme field listing(s)", skipped_schemes)
        return result

    async def _reflect_field_configuration_items(self, fc_id: str) -> dict[str, FieldConfigurationItemSnapshot]:
        async def v1() -> dict[str, FieldConfigurationItemSnapshot]:
            items: dict[str, FieldConfigurationItemSnapshot] = {}
            async for entry in common.paginate(
                self.client,
                f"{self.api_root}/fieldconfiguration/{fc_id}/{self.field_config_items_segment}",
            ):
                item = common.parse_field_configuration_item(entry)
                if item.field_id:
                    items[item.field_id] = item
            return items

        async def v2() -> dict[str, FieldConfigurationItemSnapshot]:
            return await self._reflect_field_scheme_items(fc_id)

        return await self._v1_or_v2(v1, v2)

    async def _reflect_field_scheme_items(self, scheme_id: str) -> dict[str, FieldConfigurationItemSnapshot]:
        items: dict[str, FieldConfigurationItemSnapshot] = {}
        async for entry in self.get_field_scheme_fields(scheme_id):
            item = common.parse_field_scheme_field(entry)
            if item.field_id:
                items[item.field_id] = item
        return items

    # ── Field configuration schemes ──────────────────────────────────
    async def _reflect_field_configuration_schemes(
        self,
    ) -> dict[str, FieldConfigurationSchemeSnapshot]:
        async def v1() -> dict[str, FieldConfigurationSchemeSnapshot]:
            headers: list[Any] = []
            async for entry in common.paginate(self.client, f"{self.api_root}/fieldconfigurationscheme"):
                headers.append(common.parse_fcs_header(entry))
            mappings_by_scheme = await self._reflect_fcs_mappings_by_scheme() if headers else {}
            result: dict[str, FieldConfigurationSchemeSnapshot] = {}
            for header in headers:
                result[header.id] = FieldConfigurationSchemeSnapshot(
                    id=header.id,
                    name=header.name,
                    description=header.description,
                    mappings=tuple(mappings_by_scheme.get(header.id, ())),
                )
            return result

        return await self._v1_or_v2(v1, self._reflect_field_schemes_as_schemes)

    async def _reflect_field_schemes_as_schemes(self) -> dict[str, FieldConfigurationSchemeSnapshot]:
        """v2 has no scheme-of-configurations layer.

        Each field scheme is its own project/work-type binding, so it is also
        the thing the classic ``FieldConfigurationScheme`` slot refers to.
        Mappings stay empty: v2 expresses per-work-type behavior as inline
        field parameters rather than a work-type → configuration table, and
        the diff knows not to compare an empty mapping table (see
        ``_fcs_mappings_changed``).
        """
        result: dict[str, FieldConfigurationSchemeSnapshot] = {}
        async for entry in self._iter_field_scheme_payloads():
            header = common.parse_field_configuration_header(entry)
            result[header.id] = FieldConfigurationSchemeSnapshot(
                id=header.id,
                name=header.name,
                description=header.description,
                mappings=(),
            )
        return result

    async def _reflect_fcs_mappings_by_scheme(self):
        """One paginated ``GET /fieldconfigurationscheme/mapping``, grouped by scheme."""
        grouped: dict[str, list[Any]] = {}
        async for entry in common.paginate(self.client, f"{self.api_root}/fieldconfigurationscheme/mapping"):
            scheme_id = str(entry.get("fieldConfigurationSchemeId", ""))
            if scheme_id:
                grouped.setdefault(scheme_id, []).append(common.parse_fcs_mapping(entry))
        return grouped

    # ── Write-side operations (used by op API) ───────────────────────
    async def create_custom_field(
        self,
        *,
        name: str,
        description: str,
        type_id: str,
        searcher_key: str | None = None,
    ) -> str:
        """POST /field. Returns the new field id (e.g. ``customfield_10042``)."""
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "type": type_id,
        }
        if searcher_key:
            body["searcherKey"] = searcher_key
        result = await self.client.post_json(f"{self.api_root}/field", json=body)
        if not isinstance(result, dict) or "id" not in result:
            raise ReflectionError(f"POST /field returned no id: {result!r}")
        self._invalidate_all_field_ids()
        return str(result["id"])

    async def add_custom_field_option(
        self,
        field_id: str,
        value: str,
        *,
        parent_id: str | None = None,
        context_id: str | None = None,
    ) -> str:
        """Cloud: POST options through the field context.

        ``parent_id`` creates a cascading child option under that parent
        option id (the v3 cascading shape: a flat entry whose ``optionId``
        names the parent). ``context_id`` targets one context; omitted, the
        global/default context is used.
        """
        created = await self.add_custom_field_options(field_id, [value], parent_id=parent_id, context_id=context_id)
        return created[value]

    async def add_custom_field_options(
        self,
        field_id: str,
        values: Iterable[str],
        *,
        parent_id: str | None = None,
        context_id: str | None = None,
    ) -> dict[str, str]:
        """POST options through the field context in batches of up to 1000.

        Returns ``value -> option id``. ``parent_id`` creates cascading
        children under that parent option. ``context_id`` targets one
        context; omitted, the global/default context is used.
        """
        pending = list(values)
        if not pending:
            return {}
        ctx_id = context_id or await self._default_context_id(field_id)
        if not ctx_id:
            raise ReflectionError(f"Cloud field {field_id} has no context; cannot add option {pending[0]!r}")
        created: dict[str, str] = {}
        size = self.OPTION_CREATE_BATCH_SIZE
        for start in range(0, len(pending), size):
            chunk = pending[start : start + size]
            entries: list[dict[str, Any]] = []
            for value in chunk:
                entry: dict[str, Any] = {"value": value}
                if parent_id:
                    entry["optionId"] = parent_id
                entries.append(entry)
            result = await self.client.post_json(
                f"{self.api_root}/field/{field_id}/context/{ctx_id}/option",
                json={"options": entries},
            )
            returned = (result or {}).get("options") or []
            by_value: dict[str, str] = {}
            for index, item in enumerate(returned):
                if not isinstance(item, dict) or "id" not in item:
                    continue
                if item.get("value") is not None:
                    key = str(item["value"])
                elif index < len(chunk):
                    key = chunk[index]
                else:
                    continue
                by_value[key] = str(item["id"])
            for value in chunk:
                option_id = by_value.get(value)
                if not option_id:
                    raise ReflectionError(f"Cloud add-option for {field_id} returned no id: {result!r}")
                created[value] = option_id
        return created

    async def delete_custom_field(self, field_id: str) -> None:
        """Delete a custom field and wait for Cloud's async task.

        ``DELETE /rest/api/3/field/{id}`` answers 303 with a task-progress
        bean. Returning on that 303 left the field visible to a later
        name lookup, which is what the live suite saw after downgrade.
        A synchronous 204 still counts as done.
        """
        task = await self.client.delete_for_task(f"{self.api_root}/field/{field_id}")
        await self._await_custom_field_delete(task, field_id)
        self._invalidate_all_field_ids()
        self._default_context_id_cache.pop(field_id, None)

    async def _await_custom_field_delete(self, task: Any, field_id: str) -> None:
        """Poll a custom-field delete task until COMPLETE or a terminal failure."""
        if not isinstance(task, dict) or not task:
            return
        deadline = asyncio.get_running_loop().time() + _FIELD_DELETE_POLL_TIMEOUT
        while True:
            raw_status = task.get("status")
            status = str(raw_status).upper() if raw_status not in (None, "") else None
            if status == "COMPLETE":
                return
            if status in _FIELD_DELETE_FAILED:
                raise TransportError(f"custom field {field_id} delete task failed: {str(task)[:300]}")
            poll_path = task.get("self") or task.get("location")
            if not poll_path:
                detail = status or "no status"
                raise TransportError(
                    f"custom field {field_id} delete is not complete ({detail}) and the "
                    f"task carries no self/location link to poll: {str(task)[:300]}"
                )
            if status is not None and status not in _FIELD_DELETE_IN_PROGRESS:
                raise TransportError(
                    f"custom field {field_id} delete task failed: unexpected status {status}: {str(task)[:300]}"
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise TransportError(
                    f"custom field {field_id} delete did not finish within "
                    f"{_FIELD_DELETE_POLL_TIMEOUT:.0f}s; check {poll_path}"
                )
            await asyncio.sleep(_FIELD_DELETE_POLL_DELAY)
            nxt = await self.client.get_json(str(poll_path))
            if isinstance(nxt, dict):
                task = nxt

    async def update_custom_field(
        self,
        field_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        searcher_key: str | None = None,
    ) -> None:
        body = _body(name=name, description=description, searcherKey=searcher_key)
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/field/{field_id}", json=body)

    async def delete_custom_field_option(
        self,
        field_id: str,
        option_id: str,
        *,
        context_id: str | None = None,
    ) -> None:
        """Cloud: DELETE option through the field context."""
        ctx_id = context_id or await self._default_context_id(field_id)
        if not ctx_id:
            raise ReflectionError(f"Cloud field {field_id} has no context; cannot delete option {option_id!r}")
        try:
            await self.client.delete(f"{self.api_root}/field/{field_id}/context/{ctx_id}/option/{option_id}")
        except NotFoundError:
            return

    async def _default_context_id(self, field_id: str) -> str | None:
        if field_id in self._default_context_id_cache:
            return self._default_context_id_cache[field_id]
        contexts: list[dict[str, Any]] = []
        async for ctx in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context"):
            contexts.append(ctx)
        ctx_id: str | None
        if not contexts:
            ctx_id = None
        else:
            # The API does not guarantee context ordering and the default
            # context is not necessarily first; the global context is the one
            # that applies to every issue, so prefer it explicitly and fall
            # back to the first entry otherwise.
            ctx_id = None
            for ctx in contexts:
                if ctx.get("isGlobalContext") is True:
                    ctx_id = str(ctx.get("id", "")) or None
                    break
            if ctx_id is None:
                ctx_id = str(contexts[0].get("id", "")) or None
        self._default_context_id_cache[field_id] = ctx_id
        return ctx_id

    async def list_field_contexts(self, field_id: str) -> list[dict[str, Any]]:
        contexts: list[dict[str, Any]] = []
        async for ctx in common.paginate(self.client, f"{self.api_root}/field/{field_id}/context"):
            contexts.append(ctx)
        return contexts

    async def create_field_context(
        self,
        field_id: str,
        *,
        name: str,
        description: str = "",
        project_ids: Iterable[str] = (),
        issue_type_ids: Iterable[str] = (),
    ) -> str:
        body: dict[str, Any] = {"name": name, "description": description}
        projects = [str(item) for item in project_ids]
        issue_types = [str(item) for item in issue_type_ids]
        if projects:
            body["projectIds"] = projects
        if issue_types:
            body["issueTypeIds"] = issue_types
        result = await self.client.post_json(f"{self.api_root}/field/{field_id}/context", json=body)
        self._default_context_id_cache.pop(field_id, None)
        return _expect_id(result, f"POST {self.api_root}/field/{field_id}/context")

    async def update_field_context(
        self,
        field_id: str,
        context_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(f"{self.api_root}/field/{field_id}/context/{context_id}", json=body)

    async def delete_field_context(self, field_id: str, context_id: str) -> None:
        try:
            await self.client.delete(f"{self.api_root}/field/{field_id}/context/{context_id}")
        except NotFoundError:
            pass
        self._default_context_id_cache.pop(field_id, None)

    async def assign_field_context_projects(
        self, field_id: str, context_id: str, *, project_ids: Iterable[str]
    ) -> None:
        ids = [str(item) for item in project_ids]
        if not ids:
            return
        await self.client.put_json(
            f"{self.api_root}/field/{field_id}/context/{context_id}/project",
            json={"projectIds": ids},
        )

    async def remove_field_context_projects(
        self, field_id: str, context_id: str, *, project_ids: Iterable[str]
    ) -> None:
        ids = [str(item) for item in project_ids]
        if not ids:
            return
        await self.client.post_json(
            f"{self.api_root}/field/{field_id}/context/{context_id}/project/remove",
            json={"projectIds": ids},
        )

    async def add_field_context_issue_types(
        self,
        field_id: str,
        context_id: str,
        *,
        issue_type_ids: Iterable[str] = (),
        any_issue_type: bool = False,
    ) -> None:
        body: dict[str, Any] = {}
        if any_issue_type:
            body["isAnyIssueType"] = True
        else:
            ids = [str(item) for item in issue_type_ids]
            if not ids:
                return
            body["issueTypeIds"] = ids
        await self.client.put_json(
            f"{self.api_root}/field/{field_id}/context/{context_id}/issuetype",
            json=body,
        )

    async def remove_field_context_issue_types(
        self, field_id: str, context_id: str, *, issue_type_ids: Iterable[str]
    ) -> None:
        ids = [str(item) for item in issue_type_ids]
        if not ids:
            return
        await self.client.post_json(
            f"{self.api_root}/field/{field_id}/context/{context_id}/issuetype/remove",
            json={"issueTypeIds": ids},
        )

    async def context_binding_ids(
        self, field_id: str, context_id: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
        """Return ``(project_ids, issue_type_ids, is_any_issue_type)`` for one context."""
        projects = (await self._context_project_maps(field_id)).get(context_id, ())
        issue_types = (await self._context_issue_type_maps(field_id)).get(context_id, ())
        return projects, issue_types, not issue_types

    async def field_context_option_maps(
        self, field_id: str, context_id: str
    ) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        return await self._reflect_context_options(field_id, context_id)

    async def set_field_context_default(
        self,
        field_id: str,
        context_id: str,
        *,
        type_id: str,
        value: Any,
        options: dict[str, str] | None = None,
        child_options: dict[str, dict[str, str]] | None = None,
    ) -> None:
        bean = build_default_bean(
            type_id=type_id,
            context_id=context_id,
            value=value,
            options=options or {},
            child_options=child_options or {},
        )
        try:
            await self.client.put_json(
                f"{self.api_root}/field/{field_id}/context/defaultValues",
                json={
                    "contexts": [
                        {
                            "contextId": int(context_id) if str(context_id).isdigit() else context_id,
                            "mode": "merge",
                            "defaultValues": [
                                {
                                    "isAnyIssueType": True,
                                    "operation": "set",
                                    "value": None
                                    if value is None
                                    else {k: v for k, v in bean.items() if k != "contextId"},
                                }
                            ],
                        }
                    ]
                },
            )
            return
        except (NotFoundError, BadRequestError):
            pass
        await self.client.put_json(
            f"{self.api_root}/field/{field_id}/context/defaultValue",
            json={"defaultValues": [bean]},
        )

    # ── Field configurations (classic v1) / field schemes (v2) ───────
    async def create_field_configuration(
        self,
        *,
        name: str,
        description: str = "",
    ) -> str:
        async def v2() -> str:
            scheme_id = await self.create_field_scheme(name=name, description=description)
            # Classic field configurations show every field unless it is
            # explicitly hidden. A new v2 scheme only seeds a minimal set of
            # critical fields, so associate the rest up front; hidden items
            # remove their associations in ``set_field_configuration_item``.
            await self._associate_all_fields_best_effort(scheme_id)
            return scheme_id

        async def v1() -> str:
            body: dict[str, Any] = {"name": name, "description": description}
            try:
                result = await self.client.post_json(
                    f"{self.api_root}/fieldconfiguration",
                    json=body,
                )
            except BadRequestError as exc:
                # The rollout is progressive: a tenant may have been migrated
                # between our probe and this write. Re-probe and retry on v2
                # before falling back to the actionable retirement error.
                if _is_retired_field_configuration_error(exc) and await self._probe_after_retired_error():
                    # Re-enter the v2 branch so the new scheme gets the same
                    # field associations a create that probed v2 up front gets.
                    return await self.create_field_configuration(name=name, description=description)
                raise _maybe_wrap_retired_field_configuration(exc) from exc
            return _expect_id(result, f"POST {self.api_root}/fieldconfiguration")

        return await self._v1_or_v2(v1, v2)

    async def _retry_v2_after_retired(
        self,
        exc: BadRequestError,
        v2: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Retry a classic create on Field Schemes after the retired-API 400.

        Create has no prior id, so the v2 write is a new object. Updates and
        deletes must not come through here: a classic id is not a field
        scheme id.
        """
        if _is_retired_field_configuration_error(exc) and await self._probe_after_retired_error():
            return await v2()
        raise _maybe_wrap_retired_field_configuration(exc) from exc

    async def _refuse_classic_id_replay(self, exc: BadRequestError, *, kind: str, object_id: str) -> None:
        """Refuse to replay a classic id on Field Schemes.

        The retired-API 400 means this tenant has moved. The id in state is
        a classic field-configuration or field-configuration-scheme id, and
        Field Schemes assigns its own ids. Re-probe so the next run routes
        to v2, then stop. Stamp records the field scheme id.
        """
        if _is_retired_field_configuration_error(exc) and await self._probe_after_retired_error():
            raise ConfigurationError(
                f"{kind} {object_id!r} was sent to the classic field-configuration API, "
                "and this tenant now answers the Field Schemes API. "
                "stint does not reuse that classic id on Field Schemes. "
                "Run stint stamp so state records the field scheme id, then re-run the migration."
            ) from exc
        raise _maybe_wrap_retired_field_configuration(exc) from exc

    async def delete_field_configuration(self, fc_id: str) -> None:
        async def v1() -> None:
            try:
                await self.client.delete(f"{self.api_root}/fieldconfiguration/{fc_id}")
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration", object_id=fc_id)

        async def v2() -> None:
            await self.delete_field_scheme(fc_id)

        await self._v1_or_v2(v1, v2)

    async def update_field_configuration(
        self,
        fc_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        """Rename/re-describe a classic field configuration or a field scheme."""

        async def v1() -> None:
            body = _body(name=name, description=description)
            if not body:
                return
            try:
                await self.client.put_json(f"{self.api_root}/fieldconfiguration/{fc_id}", json=body)
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration", object_id=fc_id)

        async def v2() -> None:
            await self.update_field_scheme(fc_id, name=name, description=description)

        await self._v1_or_v2(v1, v2)

    async def set_field_configuration_item(
        self,
        fc_id: str,
        *,
        field_id: str,
        required: bool = False,
        hidden: bool = False,
        description: str = "",
    ) -> None:
        async def v1() -> None:
            try:
                await self.client.put_json(
                    f"{self.api_root}/fieldconfiguration/{fc_id}/fields",
                    json={
                        "fieldConfigurationItems": [
                            {
                                "id": field_id,
                                "isRequired": required,
                                "isHidden": hidden,
                                "description": description,
                            }
                        ]
                    },
                )
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration", object_id=fc_id)

        async def v2() -> None:
            await self._set_field_scheme_item(
                fc_id,
                field_id=field_id,
                required=required,
                hidden=hidden,
                description=description,
            )

        await self._v1_or_v2(v1, v2)

    async def _set_field_scheme_item(
        self,
        scheme_id: str,
        *,
        field_id: str,
        required: bool,
        hidden: bool,
        description: str,
    ) -> None:
        """Translate one classic configuration item onto a v2 field scheme.

        v2 has no ``isHidden`` flag: hiding a field means not associating it
        with the scheme (its absence is the equivalent of hidden). A field
        marked both hidden and required is treated as hidden; Jira's classic
        model rejected that combination too.
        """
        if hidden:
            await self.remove_fields_from_field_scheme(scheme_id, field_ids=[field_id])
            return
        await self.associate_fields_with_field_scheme(scheme_id, field_ids=[field_id])
        await self.set_field_scheme_field_parameters(
            scheme_id,
            field_id=field_id,
            required=required,
            description=description,
        )

    # ── Field configuration schemes (v1) / field schemes (v2) ────────
    async def create_field_configuration_scheme(
        self,
        *,
        name: str,
        description: str = "",
    ) -> str:
        async def v1() -> str:
            body: dict[str, Any] = {"name": name, "description": description}
            try:
                result = await self.client.post_json(
                    f"{self.api_root}/fieldconfigurationscheme",
                    json=body,
                )
            except BadRequestError as exc:
                result = await self._retry_v2_after_retired(
                    exc,
                    lambda: self.create_field_configuration_scheme(name=name, description=description),
                )
                # The re-entry routes to create_field_scheme, which returns
                # the id as a plain string.
                return str(result)
            return _expect_id(result, f"POST {self.api_root}/fieldconfigurationscheme")

        async def v2() -> str:
            return await self.create_field_scheme(name=name, description=description)

        return await self._v1_or_v2(v1, v2)

    async def delete_field_configuration_scheme(self, scheme_id: str) -> None:
        async def v1() -> None:
            try:
                await self.client.delete(f"{self.api_root}/fieldconfigurationscheme/{scheme_id}")
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration scheme", object_id=scheme_id)

        async def v2() -> None:
            await self.delete_field_scheme(scheme_id)

        await self._v1_or_v2(v1, v2)

    async def update_field_configuration_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        async def v1() -> None:
            body = _body(name=name, description=description)
            if not body:
                return
            try:
                await self.client.put_json(
                    f"{self.api_root}/fieldconfigurationscheme/{scheme_id}",
                    json=body,
                )
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration scheme", object_id=scheme_id)

        async def v2() -> None:
            await self.update_field_scheme(scheme_id, name=name, description=description)

        await self._v1_or_v2(v1, v2)

    async def set_field_configuration_scheme_mappings(
        self,
        scheme_id: str,
        *,
        mappings: list[dict[str, str]],
    ) -> None:
        """mappings: [{"issueTypeId": "...", "fieldConfigurationId": "..."}, ...].

        At least one entry must have issueTypeId == "default".
        """

        async def v1() -> None:
            try:
                await self.client.put_json(
                    f"{self.api_root}/fieldconfigurationscheme/{scheme_id}/mapping",
                    json={"mappings": mappings},
                )
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration scheme", object_id=scheme_id)

        async def v2() -> None:
            await self._set_field_scheme_mappings(scheme_id, mappings=mappings)

        await self._v1_or_v2(v1, v2)

    async def set_project_field_configuration_scheme(
        self,
        *,
        project_id: str,
        scheme_id: str,
    ) -> None:
        async def v1() -> None:
            try:
                await self.client.put_json(
                    f"{self.api_root}/fieldconfigurationscheme/project",
                    json={"fieldConfigurationSchemeId": scheme_id, "projectId": project_id},
                )
            except BadRequestError as exc:
                await self._refuse_classic_id_replay(exc, kind="field configuration scheme", object_id=scheme_id)

        async def v2() -> None:
            await self.associate_projects_with_field_scheme(
                scheme_id,
                project_ids=[project_id],
            )

        await self._v1_or_v2(v1, v2)

    # ── Field Schemes API (Cloud v2, /config/fieldschemes) ───────────
    def _field_schemes_path(self, *parts: str) -> str:
        suffix = "/".join(str(p) for p in parts if p != "")
        base = f"{self.api_root}/{self.FIELD_SCHEMES_SEGMENT}"
        return f"{base}/{suffix}" if suffix else base

    async def _iter_field_scheme_payloads(
        self,
        *,
        project_ids: list[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if not project_ids:
            async for entry in common.paginate(
                self.client,
                self._field_schemes_path(),
            ):
                yield entry
            return
        # Chunked so large tenants stay within the ``projectId`` cap. (M10)
        for chunk in self._chunked_ids(project_ids, self.PROJECT_FILTER_BATCH_SIZE):
            async for entry in common.paginate(
                self.client,
                self._field_schemes_path(),
                extra_params={"projectId": [_as_api_int(pid) for pid in chunk]},
            ):
                yield entry

    def _invalidate_all_field_ids(self) -> None:
        self._all_field_ids_cache = None
        self._all_field_ids_task = None

    async def _all_field_ids(self) -> frozenset[str]:
        """Every system/custom field id, cached for the dialect session.

        ``GET /field`` omits custom fields that are not on a screen yet, so
        union it with the paginated custom-field search stint already uses
        for reflection. A failed lookup returns an empty set and is not
        cached: callers treat an empty registry as "lookup unavailable",
        and a later call retries. Concurrent callers share one in-flight
        lookup.
        """
        if self._all_field_ids_cache is not None:
            return self._all_field_ids_cache
        task = self._all_field_ids_task
        if task is None or task.done():
            task = asyncio.create_task(self._load_all_field_ids())
            self._all_field_ids_task = task
        try:
            return await task
        finally:
            if self._all_field_ids_task is task and task.done() and self._all_field_ids_cache is None:
                self._all_field_ids_task = None

    async def _load_all_field_ids(self) -> frozenset[str]:
        try:
            raw = await self.client.get_json(f"{self.api_root}/field")
            if not isinstance(raw, list):
                return frozenset()
            ids = {str(entry["id"]) for entry in raw if isinstance(entry, dict) and entry.get("id")}
            async for entry in self._iter_custom_field_payloads():
                if entry.get("id"):
                    ids.add(str(entry["id"]))
        except Exception:
            return frozenset()
        result = frozenset(ids)
        self._all_field_ids_cache = result
        return result

    async def _associate_all_fields_best_effort(self, scheme_id: str) -> None:
        """Associate every field with a newly created field scheme.

        This is the v2 equivalent of a classic field configuration's
        "everything visible unless hidden" default. Association failures are
        reported as a warning rather than raised: the scheme exists and the
        required/hidden items that follow are the part the schema author
        actually declared, so a partial association should not abort apply.
        """
        field_ids = sorted(await self._all_field_ids())
        if not field_ids:
            return
        try:
            await self.associate_fields_with_field_scheme(scheme_id, field_ids=field_ids)
        except Exception as exc:
            warnings.warn(
                f"could not associate all fields with field scheme {scheme_id}: {exc}",
                stacklevel=2,
            )

    async def _all_work_type_ids(self) -> frozenset[str]:
        """Every work type (issue type) id, cached for the session.

        Used only to express "visible everywhere except these work types" as
        ``restrictedToWorkTypes``. Returns an empty set when the lookup
        fails; the caller then keeps the field unrestricted instead of
        hiding it from work types it should still see.
        """
        if self._work_type_ids_cache is not None:
            return self._work_type_ids_cache
        try:
            raw = await self.client.get_json(f"{self.api_root}/issuetype")
        except Exception:
            return frozenset()
        if not isinstance(raw, list):
            return frozenset()
        ids = {str(entry["id"]) for entry in raw if isinstance(entry, dict) and entry.get("id") is not None}
        self._work_type_ids_cache = frozenset(ids)
        return self._work_type_ids_cache

    async def create_field_scheme(
        self,
        *,
        name: str,
        description: str = "",
    ) -> str:
        """POST /config/fieldschemes. Returns the new scheme id."""
        result = await self.client.post_json(
            self._field_schemes_path(),
            json={"name": name, "description": description},
        )
        return _expect_id(result, f"POST {self._field_schemes_path()}")

    async def update_field_scheme(
        self,
        scheme_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        body = _body(name=name, description=description)
        if not body:
            return
        await self.client.put_json(self._field_schemes_path(scheme_id), json=body)

    async def delete_field_scheme(self, scheme_id: str) -> None:
        await self.client.delete(self._field_schemes_path(scheme_id))

    async def get_field_scheme_fields(
        self,
        scheme_id: str,
        *,
        field_ids: list[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield field-association rows for one field scheme.

        Each row carries ``fieldId``, ``parameters`` (defaults across work
        types), ``restrictedToWorkTypes``, and ``workTypeParameters``.

        Rows whose ``fieldId`` the field registry doesn't know are dropped:
        Jira seeds a brand-new v2 field scheme with associations to fields
        its own registry no longer has (deleted custom fields,
        ``dataclassification``). Copying those rows back onto a scheme — the
        FCS merge does exactly that — 400s the whole association PUT. The
        registry lookup is best-effort: when it fails, nothing is filtered.
        """
        extra_params = {"fieldId": field_ids} if field_ids else None
        known_field_ids = await self._all_field_ids()
        async for entry in common.paginate(
            self.client,
            self._field_schemes_path(scheme_id, "fields"),
            extra_params=extra_params,
        ):
            row_field_id = entry.get("fieldId")
            if not row_field_id:
                continue
            if known_field_ids and str(row_field_id) not in known_field_ids:
                continue
            yield entry

    async def associate_fields_with_field_scheme(
        self,
        scheme_id: str,
        *,
        field_ids: list[str],
        restricted_to_work_types: list[str] | None = None,
    ) -> None:
        """PUT /config/fieldschemes/fields.

        ``restricted_to_work_types`` is a list of Jira issue-type ids. When
        omitted the field is associated with every work type (unrestricted).
        """
        if not field_ids:
            return
        association: dict[str, Any] = {"schemeIds": [_as_api_int(scheme_id)]}
        if restricted_to_work_types:
            association["restrictedToWorkTypes"] = [_as_api_int(wt) for wt in restricted_to_work_types]
        body = {field_id: [association] for field_id in field_ids}
        for batch in _field_scheme_batches(body, self.FIELD_SCHEME_BATCH_SIZE):
            await self._put_field_scheme_associations(batch)

    async def remove_fields_from_field_scheme(
        self,
        scheme_id: str,
        *,
        field_ids: list[str],
    ) -> None:
        """DELETE /config/fieldschemes/fields.

        Removing an association that is already absent is tolerated: Jira
        reports a per-field failure rather than a hard error, and a repeat
        apply must be a no-op.

        The 200 response body carries the per-field outcome (M14), so it is
        fetched and inspected: only "not associated" failures are tolerated
        (that is the repeat-apply no-op). Any other per-field failure raises
        with the rejected field ids. The DELETE may already have removed
        some fields, and the caller cannot unwind that, but a warning would
        let apply record the removal as done while the field stayed
        associated.
        """
        if not field_ids:
            return
        body = {field_id: {"schemeIds": [_as_api_int(scheme_id)]} for field_id in field_ids}
        for batch in _field_scheme_batches(body, self.FIELD_SCHEME_BATCH_SIZE):
            result = await self.client.delete_json(self._field_schemes_path("fields"), json=batch)
            self._raise_field_removal_failures(result)

    @staticmethod
    def _raise_field_removal_failures(result: Any) -> None:
        """Raise on per-field failures that are not the tolerated
        ``"not associated"`` case, with the offending field ids."""
        if not isinstance(result, list):
            return
        rejected: list[str] = []
        for entry in result:
            if not isinstance(entry, dict):
                continue
            field_id = str(entry.get("fieldId", ""))
            messages = [str(m) for m in entry.get("errorMessages", [])]
            errors = entry.get("errors") or {}
            messages += [str(v) for v in errors.values()] if isinstance(errors, dict) else []
            if not messages:
                continue
            if all("not associated" in m.lower() for m in messages):
                continue
            rejected.append(f"{field_id or '?'}: {'; '.join(messages)}")
        if rejected:
            raise ConfigurationError("field-scheme removal rejected: " + "; ".join(rejected))

    async def set_field_scheme_field_parameters(
        self,
        scheme_id: str,
        *,
        field_id: str,
        required: bool,
        description: str = "",
        work_type_parameters: list[dict[str, Any]] | None = None,
    ) -> None:
        """PUT /config/fieldschemes/fields/parameters.

        ``work_type_parameters`` entries are ``{"workTypeId", "isRequired",
        "description"?}`` and override the default parameters for one work
        type.
        """
        parameters: dict[str, Any] = {"isRequired": required}
        if description:
            parameters["description"] = description
        entry: dict[str, Any] = {
            "schemeIds": [_as_api_int(scheme_id)],
            "parameters": parameters,
        }
        if work_type_parameters:
            entry["workTypeParameters"] = work_type_parameters
        await self._put_field_scheme_parameters({field_id: [entry]})

    async def _put_field_scheme_parameters(self, batch: dict[str, Any]) -> None:
        """PUT /config/fieldschemes/fields/parameters with immutable-parameter tolerance.

        Jira rejects the whole request whenever any field in it cannot take
        the parameter (live v2 tenant, 2026-11: 64 system/custom fields, e.g.
        "Field created cannot have required changed"). Such a field already
        behaves as-required as declared, so with the full per-item body
        (``BadRequestError.body``) the denied fields are dropped and the
        remainder re-sent, instead of splitting every field into its own
        request. An unparseable body or any unrecognized per-item error is a
        real failure and re-raises.
        """
        pending = dict(batch)
        # Each retry drops at least one field, so len(batch)+1 is enough to
        # converge; the bound keeps a pathological server from looping.
        for _ in range(len(batch) + 1):  # pragma: no branch
            try:
                await self.client.put_json(self._field_schemes_path("fields", "parameters"), json=pending)
                return
            except BadRequestError as exc:
                body = _transport_body(exc)
                failed = _failed_field_rows(body)
                if failed is None:
                    raise
                denied = {
                    field_id
                    for field_id, error in failed.items()
                    if any(fragment in error.lower() for fragment in _TOLERABLE_PARAMETER_ERROR_FRAGMENTS)
                }
                if failed.keys() - denied:
                    raise  # an unrecognized per-item failure must propagate
                drop = denied & pending.keys()
                if not drop:
                    raise  # denials name fields we never sent: cannot converge
                for field_id in drop:
                    del pending[field_id]
                if not pending:
                    return

    async def _put_field_scheme_associations(self, batch: dict[str, Any]) -> None:
        """PUT /config/fieldschemes/fields with per-field "doesn't exist" tolerance.

        Jira seeds a brand-new v2 field scheme with associations to fields
        its own field registry no longer knows (deleted custom fields,
        ``dataclassification``; live v2 tenant, 2026-11). Re-associating such
        ids 400s the whole request with per-item "Field <id> doesn't exist"
        rows. Those ids are dropped and the remainder re-sent; any other
        per-item failure, or an unclassifiable body, propagates.
        """
        pending = dict(batch)
        for _ in range(len(batch) + 1):  # pragma: no branch
            try:
                await self.client.put_json(self._field_schemes_path("fields"), json=pending)
                return
            except BadRequestError as exc:
                failed = _failed_field_rows(_transport_body(exc))
                if failed is None:
                    raise
                drop = {
                    field_id for field_id, error in failed.items() if "doesn't exist" in error.lower()
                } & pending.keys()
                if not drop:
                    raise
                for field_id in drop:
                    del pending[field_id]
                if not pending:
                    return

    async def associate_projects_with_field_scheme(
        self,
        scheme_id: str,
        *,
        project_ids: list[str],
    ) -> None:
        """PUT /config/fieldschemes/projects: bind a scheme to projects."""
        if not project_ids:
            return
        body = {
            str(_as_api_int(scheme_id)): {
                "projectIds": [_as_api_int(pid) for pid in project_ids],
            }
        }
        await self.client.put_json(self._field_schemes_path("projects"), json=body)

    async def get_projects_with_field_schemes(
        self,
        *,
        project_ids: list[str],
    ) -> dict[str, str]:
        """project_id → scheme_id lookup for the supplied projects."""
        if not project_ids:
            return {}
        out: dict[str, str] = {}
        for chunk in self._chunked_ids(project_ids, self.PROJECT_FILTER_BATCH_SIZE):
            async for entry in common.paginate(
                self.client,
                self._field_schemes_path("projects"),
                extra_params={"projectId": [_as_api_int(pid) for pid in chunk]},
            ):
                project_id = entry.get("projectId")
                scheme_id = entry.get("schemeId")
                if project_id is not None and scheme_id is not None:
                    out[str(project_id)] = str(scheme_id)
        return out

    async def search_field_scheme_projects(self, scheme_id: str) -> list[str]:
        """Project ids currently associated with one field scheme."""
        project_ids: list[str] = []
        async for entry in common.paginate(
            self.client,
            self._field_schemes_path(scheme_id, "projects"),
        ):
            project_id = entry.get("projectId") or entry.get("id")
            if project_id is not None:
                project_ids.append(str(project_id))
        return project_ids

    async def _set_field_scheme_mappings(
        self,
        scheme_id: str,
        *,
        mappings: list[dict[str, str]],
    ) -> None:
        """Translate a classic FCS mapping table onto one v2 field scheme.

        A classic FCS maps ``issueType → fieldConfiguration``. v2 has no
        scheme-of-configurations layer: one scheme contains the fields, with
        ``restrictedToWorkTypes`` expressing which work types see each field
        and ``workTypeParameters`` expressing per-work-type required flags.

        Visibility is computed per mapping, not per source scheme: a field in
        the default configuration stays visible to every work type that does
        not override it, and a field omitted from an overriding configuration
        is hidden for that work type only. When that "all except" set is
        needed, ``GET /issuetype`` supplies the full work-type list; if the
        lookup fails the field stays unrestricted rather than being hidden
        from work types that should still see it.
        """
        source_cache: dict[str, dict[str, dict[str, Any]]] = {}

        async def fields_for(fc_id: str) -> dict[str, dict[str, Any]]:
            fields = source_cache.get(fc_id)
            if fields is None:
                fields = {
                    str(field["fieldId"]): field
                    async for field in self.get_field_scheme_fields(fc_id)
                    if field.get("fieldId")
                }
                source_cache[fc_id] = fields
            return fields

        default_fc_id: str | None = None
        by_work_type: dict[str, str] = {}
        for mapping in mappings:
            issue_type_id = str(mapping.get("issueTypeId", "default"))
            fc_id = mapping.get("fieldConfigurationId")
            if not fc_id:
                continue
            if issue_type_id == "default":
                default_fc_id = str(fc_id)
            else:
                by_work_type[issue_type_id] = str(fc_id)

        default_fields = await fields_for(default_fc_id) if default_fc_id is not None else {}
        per_work_type_fields = {wt: await fields_for(fc_id) for wt, fc_id in by_work_type.items()}

        # A default field missing from an overriding configuration is the
        # only case that needs the full work-type list to express "visible
        # everywhere except X". Avoid the extra request otherwise.
        needs_all_work_types = any(
            field_id not in per_work_type_fields[work_type]
            for field_id in default_fields
            for work_type in per_work_type_fields
        )
        all_work_types: frozenset[str] = frozenset()
        if needs_all_work_types:
            known_work_types = await self._all_work_type_ids()
            if known_work_types:
                all_work_types = known_work_types | frozenset(by_work_type)

        # field id -> None (all work types) or set of restricted work-type ids
        visibility: dict[str, set[str] | None] = {}
        default_required: dict[str, bool] = {}
        # field id -> {work type id: required}
        worktype_required: dict[str, dict[str, bool]] = {}

        all_field_ids = set(default_fields) | {
            field_id for fields in per_work_type_fields.values() for field_id in fields
        }
        for field_id in all_field_ids:
            # Work types whose overriding configuration includes the field.
            specific_visible = {work_type for work_type, fields in per_work_type_fields.items() if field_id in fields}
            if field_id in default_fields:
                excluded = set(per_work_type_fields) - specific_visible
                if not excluded:
                    visible: set[str] | None = None
                elif all_work_types:
                    visible = set(all_work_types) - excluded
                else:
                    # Cannot express "all except these" without the full
                    # list; prefer a visible field over a wrongly hidden one.
                    visible = None
                default_required[field_id] = _field_scheme_required(default_fields[field_id])
            else:
                visible = specific_visible

            if visible == set():
                # Hidden for every mapped work type: leave it unassociated.
                continue
            visibility[field_id] = visible

        for work_type, fields in per_work_type_fields.items():
            for field_id, field in fields.items():
                worktype_required.setdefault(field_id, {})[work_type] = _field_scheme_required(field)

        # Remove associations the target scheme currently has but no longer
        # wants. This is also how a field that became hidden disappears.
        current_field_ids = {
            str(field["fieldId"]) async for field in self.get_field_scheme_fields(scheme_id) if field.get("fieldId")
        }
        stale = sorted(current_field_ids - set(visibility))
        if stale:
            await self.remove_fields_from_field_scheme(scheme_id, field_ids=stale)

        if not visibility:
            return

        # Associate every desired field, restricted where it is only visible
        # to specific work types.
        association_body: dict[str, Any] = {}
        for field_id, restricted in visibility.items():
            entry: dict[str, Any] = {"schemeIds": [_as_api_int(scheme_id)]}
            if restricted:
                entry["restrictedToWorkTypes"] = sorted(_as_api_int(wt) for wt in restricted)
            association_body[field_id] = [entry]
        for batch in _field_scheme_batches(association_body, self.FIELD_SCHEME_BATCH_SIZE):
            await self._put_field_scheme_associations(batch)

        # Set required flags: defaults from the "default" mapping, then
        # per-work-type overrides from the specific mappings.
        parameter_body: dict[str, Any] = {}
        for field_id in visibility:
            entry = {
                "schemeIds": [_as_api_int(scheme_id)],
                "parameters": {"isRequired": default_required.get(field_id, False)},
            }
            overrides = worktype_required.get(field_id) or {}
            if overrides:
                entry["workTypeParameters"] = [
                    {"workTypeId": _as_api_int(wt), "isRequired": required}
                    for wt, required in sorted(overrides.items())
                ]
            parameter_body[field_id] = [entry]
        for batch in _field_scheme_batches(parameter_body, self.FIELD_SCHEME_BATCH_SIZE):
            await self._put_field_scheme_parameters(batch)

    async def field_option_maps(self, field_id: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        """Parent option values and cascading children already on the field."""
        return await self._reflect_field_options(field_id)
