"""Python routes served through a mount in another module (HTTP linkage).

A FastAPI ``APIRouter`` or a Flask ``Blueprint`` serves nothing until an application
includes it, and that usually happens in another module -- the application's own, or
an application factory -- than the one declaring its routes. The parser records each
side as a claim (:mod:`repoatlas.parsers.http_python`):

* ``python-receiver`` -- an application, router or blueprint a module constructs: its
  kind, its own prefix, and the mounts the same module makes of it;
* ``python-route`` -- a route on a router or blueprint, on a receiver the module
  imports, or with a path naming an imported constant; and a literal route on a FastAPI
  application, marked ``served_here`` (its module's edge states it, the claim adds the
  paths of the applications that mount it);
* ``python-mount`` -- an imported router mounted on an application or router, or any
  router mounted from inside an application factory;
* ``python-helper`` and ``python-helper-call`` (R2c-1) -- a same-module function that
  registers a blueprint or router on the application parameter it is handed, or hands it to
  another such function, and a call of one with an application its module proves. Each call is
  expanded here, before any chain is built, into the mounts of the application it names: the
  helper's registrations, then those of the helpers it hands the application to, breadth first,
  each helper once, at most :data:`MAX_HELPER_DEPTH` hops from the call and
  :data:`MAX_HELPER_VISITS` helpers. A registration is read as a factory's is (a mount claim
  whose owner is the call's application), so the rules below apply to it unchanged: an unreadable
  one blocks its child. A refused call, or a helper beyond the depth, adds no mount; the code of
  its refusal is a route's ``route_codes`` when the route's router is mounted nowhere else.
  A two-level child (``through``, R2c-2) is a mount only when both hops are proven by export
  tables; otherwise it adds no mount;
* ``python-class`` -- a module-level subclass of FastAPI's or Flask's application, offered
  to the modules that build an application from it;
* ``python-class-route`` -- a route on an application a module builds from a class it
  imports (or from a class of its own extending one): served at the application's root only
  if the module the class comes from offers it, the classes between it and the framework's
  and those above it in the importer at most :data:`_MAX_CLASS_DEPTH` in all. Whatever
  else it comes to is a reason in ``PythonRoutePlan.class_unproven``, never an outcome, never
  counted, never declared;
* ``python-constants`` -- a module's path-like string constants, and those it composes from
  literals and other names by an f-string or ``+``;
* ``python-script`` -- a module that runs as a script.

This stage serves a route only when every step is proven:

* each module a claim names resolves to exactly one indexed file. An absolute name is
  looked up first in the directory of the script the program runs from -- the nearest
  directory above the importer that holds a script and is no package, a script being a
  module with ``if __name__ == "__main__":`` or a file no import can name -- because
  that directory is first on the program's import path; then as
  :class:`~repoatlas.graph.py_modules.PythonModules` resolves it, in the importer's own
  project; and last, a name whose head is the importer's own outermost regular package
  from that package's parent, the only place a module importing it so is loaded from;
* the receiver it names is declared there, by that name, and is of a kind the
  decorator or the mount applies to;
* every constant in the path is a string constant, literal or composed, the named module binds
  once, resolved within :data:`MAX_CONSTANT_HOPS` modules (a composed constant naming another
  module's constant is followed; a cycle is refused);
* a chain of readable mounts, at most :data:`MAX_DEPTH` deep, reaches an application.
  A FastAPI route is served at each chain's prefixes, the router's own prefix and its
  path; a blueprint at the mount's ``url_prefix`` -- else its own -- joined to its rule,
  and only directly on an application, never nested in a blueprint.

An unreadable mount of a router -- dynamic arguments or prefix, an include on a
sub-application (unserved), a blueprint in a blueprint -- leaves that router unserved
everywhere, as an unreadable mount in its own module does.
So does an include or registration made on an application that a ``mount`` in any module
names: the mount's child key equals the owner's, so the owner is a sub-application (R1).
A ``mount`` whose child is not proven -- its module unresolved or ambiguous, a re-export, a
name no receiver declares -- counts as a mount of every application of that name in the
same repository (R5): identity not proven fails closed.
A ``mount`` of an application is *proven* when it carries ``mount_prefix`` (a literal FastAPI
prefix), its child is a FastAPI application and its owner is a FastAPI application. The child
is a sub-application still (R1) and keeps its own view, the routes at the paths its file
states; the parent's view adds ``mount_prefix`` + path, with the parent's module as the
application serving it. A chain continues through an owner that is a usable receiver -- a
sub-application mounted in turn -- ends at a factory's application, and never enters an
application twice. Any other ``mount`` blocks its child, as before: the child serves what its
own file states and nothing under a parent.
A route whose prefixes are all empty and whose path is literal is exact: its decorator
alone states it, and keeps its lines. Anything else is composed.

Everything is repository-local: modules resolve inside the importer's own project or
script directory, so a repository's share of the plan is the plan of its claims alone.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from repoatlas.graph.deploy_identity import dockerfile_script
from repoatlas.graph.keys import global_key
from repoatlas.graph.py_modules import PythonModules
from repoatlas.graph.resolution import ResolutionIndex
from repoatlas.models import http
from repoatlas.models.parsing import EntityType
from repoatlas.parsers.http_facts import (
    DOCKERFILE_COMMAND,
    EXACT,
    HELPER_CALL_ROLE,
    HELPER_ROLE,
    PYTHON_CLASS,
    PYTHON_CLASS_ROUTE,
    PYTHON_CONSTANTS,
    PYTHON_MOUNT,
    PYTHON_PLACEHOLDERS,
    PYTHON_RECEIVER,
    PYTHON_ROUTE,
    PYTHON_ROUTER_LISTS,
    PYTHON_SCRIPT,
)
from repoatlas.parsers.http_python import (
    _MAX_CLASS_DEPTH,
    _PATH_KEYWORDS,
    _PATH_POSITIONAL,
    _PREFIX_KEYWORDS,
    IMPORTED_CLASS,
    PY_HELPER_CHAIN_TOO_DEEP,
    _fastapi_prefix,
    _path_like,
    flask_join,
    init_fits,
    reaching_keywords,
)
from repoatlas.storage.protocols import EntityRecord, FileRow, UnresolvedRefRecord

#: Routers nested in routers, counted from the application: deeper than anyone writes.
MAX_DEPTH = 4
#: Modules one imported constant is followed through: a composed constant may name another's.
MAX_CONSTANT_HOPS = 4
#: Helpers a call hands an application through, counted from the called one (1): deeper than
#: anyone writes. A helper beyond it adds no mount (``python-helper-chain-too-deep``).
MAX_HELPER_DEPTH = 4
#: Helpers one call of a helper reaches, at most.
MAX_HELPER_VISITS = 1024

PROMOTED = "promoted"
MODULE_UNRESOLVED = "the module it names does not resolve"
NOT_DECLARED = "no application, router or blueprint of that name is declared there"
#: The name is a placeholder its module binds to ``None``: other code assigns the router at run
#: time, and which one depends on import order, which is not read.
PLACEHOLDER = "a placeholder its module binds to None; the router is assigned at run time"
WRONG_KIND = "the decorator does not apply to that kind of receiver"
CONSTANT_UNRESOLVED = "a name in the path is no string constant of the module it names"
UNREADABLE_MOUNT = "a mount of its router cannot be read"
NOT_MOUNTED = "not mounted by a proven application"
#: A route its own module already serves, on a router no other module mounts.
SERVED_HERE = "served by its own module's mount"
#: Why a class route is not served: diagnostics in ``PythonRoutePlan.class_unproven``, never
#: outcomes.
CLASS_NOT_OFFERED = "no application subclass of that name is offered there"
CLASS_NOT_AN_APPLICATION = "the class it names does not build an application"
CLASS_TOO_DEEP = "the class stands too many classes above the framework's"
CLASS_NO_ROUTE = "the application's route is no route"
CLASS_INIT_UNPROVEN = "an __init__ of the class may change where its routes are served"
#: Re-exports followed from the module a class is imported from to the one that defines it.
MAX_REEXPORT_HOPS = 2

_FASTAPI_APP = "fastapi-app"
_FASTAPI_ROUTER = "fastapi-router"
_FLASK_APP = "flask-app"
_FLASK_BLUEPRINT = "flask-blueprint"
_APPLICATIONS = frozenset({_FASTAPI_APP, _FLASK_APP})
#: The registrations a helper's claim may carry, each with the kind of application it applies to.
_HELPER_CALLS = frozenset({("register_blueprint", _FLASK_APP), ("include_router", _FASTAPI_APP)})
_FAMILY = {
    _FASTAPI_APP: "fastapi",
    _FASTAPI_ROUTER: "fastapi",
    _FLASK_APP: "flask",
    _FLASK_BLUEPRINT: "flask",
}
_PACKAGE_FILES = ("__init__.py", "__init__.pyi")

Key = tuple[int, str]
#: A file's export table by file id (``None``: none stored or unreadable), for the two-level
#: children (R2c-2) whose hops a package's own names must prove.
ExportTables = Callable[[int], Mapping[str, object] | None]
#: ``(file id, first line, last line, role)``: a claim that caused a refusal, for a reader to
#: place it (R1 diagnostics). Never read by a decision.
Place = tuple[int, int | None, int | None, str]

#: Diagnostic codes this stage establishes itself (R1): a flag set beside an unchanged return.
CODE_CONSTANT_HOPS = "python-constant-hops"
CODE_ROUTER_PATH_UNROOTED = "python-router-path-unrooted"
CODE_CHAIN_TOO_DEEP = "python-chain-too-deep"


def claim_place(claim: UnresolvedRefRecord, role: str) -> Place:
    return (claim.file_id, claim.line_start, claim.line_end, role)


def ordered_places(places: Sequence[Place]) -> tuple[Place, ...]:
    """The places without repeats, in a fixed order."""
    return tuple(sorted(set(places), key=lambda p: (p[0], p[1] or 0, p[2] or 0, p[3])))


@dataclass(slots=True)
class _Trace:
    """What one route claim's evaluation met, beside its unchanged result (R1 diagnostics)."""

    #: The receiver the route names, once its module resolved.
    key: Key | None = None
    #: The path text, once every part of it was evaluated.
    path: str | None = None
    #: A router or mount chain cut by :data:`MAX_DEPTH`.
    deep: bool = False
    #: A constant followed through :data:`MAX_CONSTANT_HOPS` modules and no further.
    hops: bool = False
    #: A constant that names itself again (not a bound).
    cycle: bool = False
    #: A router route whose path has no leading ``/``.
    unrooted: bool = False


@dataclass(frozen=True, slots=True)
class PendingRoute:
    """A route a handler serves, proven here, its route node not yet interned."""

    src_id: int
    body: str
    repo_id: int
    file_id: int
    line_start: int | None
    line_end: int | None
    #: The modules constructing the applications that serve it (file ids): what a
    #: deployment's command must run for its identity to expose the route. Empty when
    #: the stage does not trace its applications.
    roots: frozenset[int] = frozenset()
    #: The line its claim states it at, cited when the route itself is composed.
    declared_at: int | None = None

    @property
    def target(self) -> EntityRecord:
        return EntityRecord(
            type=EntityType.HTTP_ROUTE,
            key=global_key(EntityType.HTTP_ROUTE, self.body),
            name=self.body,
            qualified_name=self.body,
        )


@dataclass(slots=True)
class PythonRoutePlan:
    routes: list[PendingRoute] = field(default_factory=list)
    #: Route claim id → ``promoted`` or why not.
    outcomes: dict[int, str] = field(default_factory=dict)
    #: Route claim id → the route bodies it is served at.
    promoted: dict[int, tuple[str, ...]] = field(default_factory=dict)
    #: Route claim id → its receiver-relative route body, when it is served nowhere.
    declared: dict[int, str] = field(default_factory=dict)
    resolved: int = 0
    unresolved: int = 0
    #: Class-route claim id → why its class is no proven application (diagnostic only). Never
    #: merged into ``outcomes``, never counted in ``unresolved``, never in ``declared``: a route
    #: on a receiver whose class only another module could vouch for is not a declared route.
    class_unproven: dict[int, str] = field(default_factory=dict)
    #: Diagnostic facts (R1), recorded beside the results above and read by none of them.
    #: Route (or class route) claim id → the code of the flag the stage itself set when the
    #: claim was not served: ``python-constant-hops``, ``python-router-path-unrooted`` or
    #: ``python-chain-too-deep``. A claim with no such flag has no entry.
    route_codes: dict[int, str] = field(default_factory=dict)
    #: Claim id → the receiver-relative route body its path evaluates to, for a claim that is not
    #: served and not in ``declared`` (a path built from constants, say).
    resolved_routes: dict[int, str] = field(default_factory=dict)
    #: Claim id → the mounts that left its router unreadable (file, lines, ``mount``).
    related: dict[int, tuple[Place, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Receiver:
    kind: str
    prefix: str | None
    usable: bool
    #: Prefixes of the mounts its own module makes of it, on applications there.
    mounts: tuple[str | None, ...]


@dataclass(frozen=True, slots=True)
class _Mount:
    owner: Key
    owner_kind: str
    call: str
    prefix: str | None


def _meta(claim: UnresolvedRefRecord) -> dict[str, str]:
    loaded = json.loads(claim.meta_json) if claim.meta_json else {}
    return {str(k): str(v) for k, v in loaded.items()}


def _mount_path(meta: Mapping[str, str]) -> str | None:
    """The literal path an application ``mount`` claim states, when it states one."""
    raw = meta.get("mount_prefix")
    if raw is None:
        return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    return loaded if isinstance(loaded, str) and loaded else None


def _parent(path: str) -> str:
    """The directory of a repository-relative POSIX path, ``""`` at the root."""
    return path.rpartition("/")[0]


def _join(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory else name


@dataclass(frozen=True, slots=True)
class _Layout:
    directories: frozenset[str]
    #: Directories a script runs from: none of them a package, unless a Dockerfile's own
    #: command runs a script there.
    scripts: frozenset[str]


class _Imports:
    """Module names, resolved the way the program that imports them would."""

    def __init__(
        self,
        modules: PythonModules,
        index: ResolutionIndex,
        scripts: Sequence[UnresolvedRefRecord],
        by_id: Mapping[int, FileRow],
        commands: Sequence[UnresolvedRefRecord] = (),
    ) -> None:
        self._modules = modules
        self._index = index
        self._claimed: dict[int, set[str]] = defaultdict(set)
        for claim in scripts:
            row = by_id.get(claim.file_id)
            if row is not None:
                self._claimed[row.repo_id].add(_parent(row.rel_path))
        self._commands: dict[int, list[tuple[UnresolvedRefRecord, str]]] = defaultdict(list)
        for claim in commands:
            row = by_id.get(claim.file_id)
            if row is not None:
                self._commands[row.repo_id].append((claim, row.rel_path))
        #: Read on first use: only repositories a claim resolves in pay for a layout.
        self._layouts: dict[int, _Layout] = {}

    def _layout(self, repo_id: int) -> _Layout:
        layout = self._layouts.get(repo_id)
        if layout is None:
            files = self._index.files_by_repo.get(repo_id, {})
            directories: set[str] = set()
            roots = set(self._claimed.get(repo_id, ()))
            for path in files:
                parent, _, name = path.rpartition("/")
                if name.endswith(".py") and not name[:-3].isidentifier():
                    roots.add(parent)
                while parent and parent not in directories:
                    directories.add(parent)
                    parent = _parent(parent)
            stated = set()
            for claim, dockerfile in self._commands.get(repo_id, ()):
                script = dockerfile_script(claim, dockerfile, set(files), directories)
                if script is not None and script.endswith(".py"):
                    stated.add(_parent(script))
            layout = _Layout(
                frozenset(directories),
                frozenset(
                    directory
                    for directory in roots
                    if not any(_join(directory, name) in files for name in _PACKAGE_FILES)
                )
                | stated,
            )
            self._layouts[repo_id] = layout
        return layout

    def resolve(self, origin: FileRow, module: str) -> FileRow | None:
        if module.startswith("."):
            target = self._modules.resolve(origin, module)
            return None if isinstance(target, str) else target.file
        script = self._script_directory(origin)
        found = self._under(origin.repo_id, script, module) if script is not None else None
        if found is not None:
            return found
        target = self._modules.resolve(origin, module)
        if not isinstance(target, str):
            return target.file
        return self._own_package(origin, module)

    def submodule(self, package: FileRow, name: str) -> FileRow | None:
        return self._modules.submodule(package, name)

    def _script_directory(self, origin: FileRow) -> str | None:
        """The nearest directory at or above ``origin`` that holds a script."""
        scripts = self._layout(origin.repo_id).scripts
        directory = _parent(origin.rel_path)
        while directory not in scripts:
            if not directory:
                return None
            directory = _parent(directory)
        return directory

    def _own_package(self, origin: FileRow, module: str) -> FileRow | None:
        """``from src.interfaces import x`` inside the regular package ``src``.

        A module of a regular package that names its outermost package absolutely is
        only ever loaded with that package's parent directory on the import path, so
        the name resolves there.
        """
        files = self._index.files_by_repo.get(origin.repo_id, {})
        outermost: str | None = None
        directory = _parent(origin.rel_path)
        while directory and any(_join(directory, name) in files for name in _PACKAGE_FILES):
            outermost = directory
            directory = _parent(directory)
        if outermost is None or module.split(".")[0] != outermost.rpartition("/")[2]:
            return None
        return self._under(origin.repo_id, _parent(outermost), module)

    def _under(self, repo_id: int, directory: str, module: str) -> FileRow | None:
        """The file ``module`` names when ``directory`` is on the import path."""
        files = self._index.files_by_repo.get(repo_id, {})
        parts = module.split(".")
        if not all(part.isidentifier() for part in parts):
            return None
        directories = self._layout(repo_id).directories
        for part in parts[:-1]:
            directory = _join(directory, part)
            if directory not in directories:
                return None
        base = _join(directory, parts[-1])
        # A regular package before a module of the same name, as CPython looks.
        for candidate in (*(f"{base}/{name}" for name in _PACKAGE_FILES), f"{base}.py"):
            if candidate in files:
                return files[candidate]
        return None


def plan_python_routes(
    grouped: Mapping[str, Sequence[UnresolvedRefRecord]],
    modules: Callable[[], PythonModules],
    index: ResolutionIndex,
    by_id: Mapping[int, FileRow],
    *,
    tables: ExportTables | None = None,
) -> PythonRoutePlan:
    """Serve every Python route claim a proven mount chain reaches. Writes nothing.

    ``tables`` gives a file's export table, for the two-level children (R2c-2); without it
    every two-level child is refused."""
    plan = PythonRoutePlan()
    claims = grouped.get(PYTHON_ROUTE, ())
    class_claims = grouped.get(PYTHON_CLASS_ROUTE, ())
    if not claims and not class_claims:
        return plan
    imports = _Imports(
        modules(),
        index,
        grouped.get(PYTHON_SCRIPT, ()),
        by_id,
        grouped.get(DOCKERFILE_COMMAND, ()),
    )

    receivers: dict[Key, _Receiver] = {}
    for claim in grouped.get(PYTHON_RECEIVER, ()):
        meta = _meta(claim)
        receivers[(claim.file_id, claim.target_key)] = _Receiver(
            kind=meta.get("kind", ""),
            prefix=json.loads(meta.get("prefix", "null")),
            usable=meta.get("usable") == "true",
            mounts=tuple(json.loads(meta.get("mounts", "[]"))),
        )
    constants: dict[int, dict[str, str]] = {}
    composed: dict[int, dict[str, list[list[str]]]] = {}
    for claim in grouped.get(PYTHON_CONSTANTS, ()):
        meta = _meta(claim)
        table = json.loads(meta.get("constants", "{}"))
        constants[claim.file_id] = {name: value for name, (value, _) in table.items()}
        offered = json.loads(meta.get("composed", "{}"))
        composed[claim.file_id] = {name: entry[0] for name, entry in offered.items()}

    classes = _Classes(imports, tables, _offered_classes(grouped.get(PYTHON_CLASS, ())))
    #: Class-route claim id → what its class proves, or why it proves nothing.
    class_found: dict[int, _Resolved | str] = {}
    #: Class-route claim id → the router or blueprint of its own module it stands on.
    class_keys: dict[int, Key] = {}
    for claim in class_claims:
        origin = by_id.get(claim.file_id)
        if claim.id is None or origin is None:
            continue
        meta = _meta(claim)
        found = classes.built(origin, meta)
        class_found[claim.id] = found
        if isinstance(found, _Resolved) and found.kind in _PATH_KEYWORDS:
            key = (claim.file_id, claim.target_key)
            class_keys[claim.id] = key
            if key not in receivers:
                receivers[key] = _class_router(found.kind, found.inits, meta.get("ctor"))

    applications: dict[tuple[int, str], list[Key]] = defaultdict(list)
    for key, receiver in receivers.items():
        declared_in = by_id.get(key[0])
        if receiver.kind in _APPLICATIONS and declared_in is not None:
            applications[(declared_in.repo_id, key[1])].append(key)

    mounts: dict[Key, list[_Mount]] = defaultdict(list)
    #: Application → the (owner, prefix) of every proven mount of it on another application.
    app_mounts: dict[Key, list[tuple[Key, str]]] = defaultdict(list)
    mounted_apps: set[Key] = set()
    blocked: set[Key] = set()
    #: Where each blocked receiver was blocked: the mount claims (diagnostics only).
    blocked_at: dict[Key, list[Place]] = defaultdict(list)
    readable: list[tuple[Key, _Mount, Place]] = []

    router_lists: dict[int, dict[str, list[list[str | None]]]] = {}
    for claim in grouped.get(PYTHON_ROUTER_LISTS, ()):
        router_lists[claim.file_id] = json.loads(_meta(claim).get("lists", "{}"))

    def add_mount(meta: Mapping[str, str], file_id: int, name: str, where: Place) -> None:
        """One mount of ``name`` (a child of the module the mount stands in), as a mount claim
        states it -- or a helper's registration, expanded for a call (R2c-1). A mount of each
        element of an imported list (``each``) is one mount per element the list's module
        offers; none when it offers no such list."""
        origin = by_id.get(file_id)
        if origin is None:
            return
        raw = meta.get("owner_classes")
        if raw is not None and classes.owner_kind(origin, raw) != meta.get("owner_kind"):
            return  # an owner no class proves the application it is said to be
        if meta.get("each") == "true":
            if meta.get("call") == "mount":
                return
            listed = imports.resolve(origin, meta.get("module", ""))
            elements = router_lists.get(listed.file_id, {}).get(name) if listed else None
            for module, element in elements or ():
                if listed is not None and isinstance(element, str):
                    found = _key(imports, listed, module, element)
                    if found is not None:
                        add_child(meta, origin, found, element, where)
            return
        add_child(meta, origin, _child_key(imports, tables, origin, meta, name), name, where)

    def add_child(
        meta: Mapping[str, str], origin: FileRow, child: Key | None, name: str, where: Place
    ) -> None:
        file_id = origin.file_id
        if meta.get("call") == "mount" and (child is None or child not in receivers):
            # Identity not proven: any application of that name in this repository may be it.
            blocked.update(applications.get((origin.repo_id, name), ()))
            for application in applications.get((origin.repo_id, name), ()):
                blocked_at[application].append(where)
        if child is None:
            return
        mounted_at = _mount_path(meta)
        if (
            meta.get("call") == "mount"
            and mounted_at is not None
            and meta.get("owner_kind") == _FASTAPI_APP
            and child in receivers
            and receivers[child].kind == _FASTAPI_APP
        ):
            # Proven: a sub-application still (R1), served under the mount besides its own paths.
            app_mounts[child].append(((file_id, meta.get("owner", "")), mounted_at))
            mounted_apps.add(child)
            return
        if meta.get("readable") != "true":
            blocked.add(child)
            blocked_at[child].append(where)
            return
        mount = _Mount(
            owner=(file_id, meta.get("owner", "")),
            owner_kind=meta.get("owner_kind", ""),
            call=meta.get("call", ""),
            prefix=json.loads(meta.get("prefix", "null")),
        )
        readable.append((child, mount, where))

    for claim in grouped.get(PYTHON_MOUNT, ()):
        add_mount(_meta(claim), claim.file_id, claim.target_key, claim_place(claim, "mount"))
    # Each call of a helper, before any chain is built: its registrations are mounts of the
    # application the call names. A refused one adds none; its children keep the code.
    refused = _expand_helpers(grouped, imports, by_id, add_mount, tables, classes)
    # An include or registration on a sub-application is unreadable, whatever module mounts it.
    # Decided against the sub-applications as every mount claim leaves them, so the claims'
    # order does not matter; the children it adds are routers, never applications.
    sub_applications = frozenset(blocked | mounted_apps)
    for child, mount, where in readable:
        if mount.owner_kind in _APPLICATIONS and mount.owner in sub_applications:
            blocked.add(child)
            blocked_at[child].append(where)
            continue
        mounts[child].append(mount)

    chains = _Chains(receivers, mounts, blocked, app_mounts)

    def settle(
        claim: UnresolvedRefRecord,
        outcome: str,
        bodies: list[str],
        exact: dict[str, tuple[bool, frozenset[int]]],
        trace: _Trace,
    ) -> None:
        """Record a route claim's outcome, as a router's or an application's route."""
        _record_facts(plan, claim, outcome, trace, blocked_at, _relative(claim) is not None)
        if (
            outcome == NOT_MOUNTED
            and claim.id is not None
            and trace.key is not None
            and trace.key in refused
            and claim.id not in plan.route_codes
        ):
            # Its router is registered by a helper call that was refused, or past the depth.
            plan.route_codes[claim.id] = refused[trace.key]
        if claim.id is not None:
            plan.outcomes[claim.id] = outcome
        if outcome == PROMOTED:
            plan.resolved += 1
            origin = by_id[claim.file_id]
            for body in bodies:
                plan.routes.append(
                    PendingRoute(
                        src_id=claim.src_id,
                        body=body,
                        repo_id=origin.repo_id,
                        file_id=origin.file_id,
                        line_start=claim.line_start if exact[body][0] else None,
                        line_end=claim.line_end if exact[body][0] else None,
                        roots=exact[body][1],
                        declared_at=claim.line_start,
                    )
                )
            if claim.id is not None:
                plan.promoted[claim.id] = tuple(bodies)
            return
        if outcome == SERVED_HERE:
            return
        plan.unresolved += 1
        relative = _relative(claim)
        if claim.id is not None and relative is not None:
            plan.declared[claim.id] = relative

    placeholders = {
        (claim.file_id, name)
        for claim in grouped.get(PYTHON_PLACEHOLDERS, ())
        for name in json.loads(_meta(claim).get("names", "[]"))
    }
    for claim in claims:
        trace = _Trace()
        outcome, bodies, exact = _route(
            claim, imports, receivers, constants, composed, chains, by_id, trace
        )
        if outcome == NOT_DECLARED and trace.key in placeholders:
            outcome = PLACEHOLDER
        settle(claim, outcome, bodies, exact, trace)

    for claim in class_claims:
        trace = _Trace()
        if claim.id is not None and claim.id in class_keys:
            # A route on a router or blueprint built from a class another module offers.
            outcome, bodies, exact = _route(
                claim,
                imports,
                receivers,
                constants,
                composed,
                chains,
                by_id,
                trace,
                key=class_keys[claim.id],
            )
            settle(claim, outcome, bodies, exact, trace)
            continue
        found = class_found.get(claim.id, MODULE_UNRESOLVED) if claim.id is not None else ""
        outcome, bodies, exact = _class_route(
            claim, found, imports, constants, composed, by_id, trace
        )
        _record_facts(plan, claim, outcome, trace, blocked_at, False)
        if outcome != PROMOTED:
            if claim.id is not None:
                plan.class_unproven[claim.id] = outcome
            continue
        plan.resolved += 1
        origin = by_id[claim.file_id]
        for body in bodies:
            plan.routes.append(
                PendingRoute(
                    src_id=claim.src_id,
                    body=body,
                    repo_id=origin.repo_id,
                    file_id=origin.file_id,
                    line_start=claim.line_start if exact[body][0] else None,
                    line_end=claim.line_end if exact[body][0] else None,
                    roots=exact[body][1],
                    declared_at=claim.line_start,
                )
            )
        if claim.id is not None:
            plan.outcomes[claim.id] = outcome
            plan.promoted[claim.id] = tuple(bodies)
    return plan


@dataclass(frozen=True, slots=True)
class _Helper:
    """A same-module helper as its claim states it (R2c-1)."""

    #: Its registrations, each a mount claim's meta without the owner, and the lines.
    mounts: tuple[dict[str, object], ...]
    #: The same-module helpers it hands the application to.
    calls: tuple[str, ...]
    #: What it refused: ``code``, ``line``, and the child (``module``, ``name``) when readable.
    refusals: tuple[dict[str, object], ...]


def _entries(raw: str | None) -> tuple[dict[str, object], ...]:
    """The objects of a JSON list a helper claim carries; none for anything else."""
    try:
        loaded = json.loads(raw or "[]")
    except ValueError:
        return ()
    if not isinstance(loaded, list):
        return ()
    return tuple(entry for entry in loaded if isinstance(entry, dict))


def _helper_closure(helpers: Mapping[Key, _Helper], start: Key) -> list[tuple[Key, int]]:
    """The helpers a call of ``start`` reaches, each once, with its hops from the call (``start``
    is 1): breadth first, so a helper is met at its fewest. A cycle ends where it comes back; a
    name that is no helper is not followed; at most :data:`MAX_HELPER_VISITS` are returned."""
    found: list[tuple[Key, int]] = []
    seen = {start}
    queue = deque([(start, 1)])
    while queue and len(found) < MAX_HELPER_VISITS:
        key, depth = queue.popleft()
        helper = helpers.get(key)
        if helper is None:
            continue
        found.append((key, depth))
        for callee in helper.calls:
            target = (key[0], callee)
            if target not in seen:
                seen.add(target)
                queue.append((target, depth + 1))
    return found


def _expand_helpers(
    grouped: Mapping[str, Sequence[UnresolvedRefRecord]],
    imports: _Imports,
    by_id: Mapping[int, FileRow],
    add_mount: Callable[[Mapping[str, str], int, str, Place], None],
    tables: ExportTables | None,
    classes: _Classes | None = None,
) -> dict[Key, str]:
    """Hand every accepted helper call's registrations to ``add_mount``, as mounts of the
    application the call names, in the module the call stands in.

    A call that was refused when it was read, and a helper more than :data:`MAX_HELPER_DEPTH`
    hops from the call, add nothing. The result is the code of the refusal for each child they
    would have mounted (and for each child a helper itself refused with its child readable), for
    a route whose router is mounted nowhere else.
    """
    helpers: dict[Key, _Helper] = {}
    for claim in grouped.get(HELPER_ROLE, ()):
        meta = _meta(claim)
        helpers[(claim.file_id, claim.target_key)] = _Helper(
            mounts=_entries(meta.get("mounts")),
            calls=tuple(str(entry.get("callee", "")) for entry in _entries(meta.get("calls"))),
            refusals=_entries(meta.get("refusals")),
        )
    refused: dict[Key, str] = {}
    for call in grouped.get(HELPER_CALL_ROLE, ()):
        origin = by_id.get(call.file_id)
        if origin is None:
            continue
        meta = _meta(call)
        owner, owner_kind = meta.get("owner", ""), meta.get("owner_kind", "")
        raw = meta.get("owner_classes")
        if raw is not None:
            # An application built from classes other modules define: their kind, if one.
            owner_kind = (classes.owner_kind(origin, raw) if classes is not None else None) or ""
        refusal = meta.get("refusal")
        for key, depth in _helper_closure(helpers, (call.file_id, call.target_key)):
            helper = helpers[key]
            code = refusal or (PY_HELPER_CHAIN_TOO_DEEP if depth > MAX_HELPER_DEPTH else None)
            if code is None:
                for found in helper.refusals:
                    name = found.get("name")
                    if not (isinstance(name, str) and name):
                        continue
                    fields = {str(k): v for k, v in found.items() if isinstance(v, str)}
                    child = _child_key(imports, tables, origin, fields, name)
                    if child is not None:
                        refused.setdefault(child, str(found.get("code", "")))
            for entry in helper.mounts:
                fields = {str(k): str(v) for k, v in entry.items()}
                name = fields.get("name", "")
                if not name:
                    continue
                if code is not None:
                    child = _child_key(imports, tables, origin, fields, name)
                    if child is not None:
                        refused.setdefault(child, code)
                    continue
                if not owner or (fields.get("call"), owner_kind) not in _HELPER_CALLS:
                    continue
                fields["owner"], fields["owner_kind"] = owner, owner_kind
                if meta.get("readable") != "true":
                    fields["readable"] = "false"
                add_mount(fields, call.file_id, name, claim_place(call, "mount"))
    return refused


def _record_facts(
    plan: PythonRoutePlan,
    claim: UnresolvedRefRecord,
    outcome: str,
    trace: _Trace,
    blocked_at: Mapping[Key, Sequence[Place]],
    will_declare: bool,
) -> None:
    """Record, beside a claim's unchanged outcome, what its evaluation met (R1 diagnostics).

    Nothing is recorded for a claim that is served. ``will_declare``: the claim lands in
    ``plan.declared``, whose route body is already a fact of the plan."""
    if claim.id is None or outcome in (PROMOTED, SERVED_HERE):
        return
    code: str | None = None
    if outcome == CONSTANT_UNRESOLVED and trace.hops:
        code = CODE_CONSTANT_HOPS
    elif outcome == NOT_MOUNTED and trace.unrooted:
        code = CODE_ROUTER_PATH_UNROOTED
    elif outcome == NOT_MOUNTED and trace.deep:
        code = CODE_CHAIN_TOO_DEEP
    if code is not None:
        plan.route_codes[claim.id] = code
    if outcome == UNREADABLE_MOUNT and trace.key is not None and blocked_at.get(trace.key):
        plan.related[claim.id] = ordered_places(blocked_at[trace.key])
    if trace.path is not None and not will_declare:
        route = http.route_path(trace.path or "/")
        body = http.route_body(_meta(claim).get("method", ""), route) if route is not None else ""
        if body and http.canonical_route(body) is not None:
            plan.resolved_routes[claim.id] = body


@dataclass(frozen=True, slots=True)
class _Offered:
    """A class a module offers (``python-class``)."""

    #: The framework kind it stands on, or :data:`IMPORTED_CLASS` when ``base`` says.
    kind: str
    #: The module's own classes between it and ``base`` (or the framework's class).
    depth: int
    #: The own ``__init__`` facts of those classes, nearest first.
    inits: tuple[Mapping[str, object], ...]
    #: ``(module, class)`` another module defines that it extends, as the module imports it.
    base: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class _Resolved:
    """What a class proves, down to the framework's: its kind, the classes between, and the own
    ``__init__`` facts of each on the way."""

    kind: str
    depth: int
    inits: tuple[Mapping[str, object], ...]


def _init_list(raw: str | None) -> tuple[Mapping[str, object], ...]:
    try:
        loaded = json.loads(raw or "[]")
    except ValueError:
        return ()
    if not isinstance(loaded, list):
        return ()
    return tuple(entry for entry in loaded if isinstance(entry, dict))


def _offered_classes(claims: Sequence[UnresolvedRefRecord]) -> dict[Key, _Offered]:
    """Each class a module offers, by (its file, its name)."""
    offered: dict[Key, _Offered] = {}
    for claim in claims:
        meta = _meta(claim)
        depth = meta.get("depth", "")
        if not depth.isdigit():
            continue
        kind = meta.get("kind", "")
        base = None
        if kind == IMPORTED_CLASS:
            module, name = meta.get("base_module", ""), meta.get("base_class", "")
            if not module or not name:
                continue
            base = (module, name)
        offered[(claim.file_id, claim.target_key)] = _Offered(
            kind, int(depth), _init_list(meta.get("init")), base
        )
    return offered


class _Classes:
    """The classes modules offer, followed from where a module imports one to the framework's:
    through at most :data:`MAX_REEXPORT_HOPS` re-exports (``from .base import C`` in a package,
    proven by its export table) and through classes that extend another module's, at most
    :data:`_MAX_CLASS_DEPTH` classes in all."""

    def __init__(
        self, imports: _Imports, tables: ExportTables | None, offered: Mapping[Key, _Offered]
    ) -> None:
        self._imports = imports
        self._tables = tables
        self._offered = offered

    def resolve(self, origin: FileRow, module: str, name: str, spent: int = 0) -> _Resolved | str:
        """What the class ``origin`` imports as ``module.name`` proves, or why it proves nothing:
        :data:`MODULE_UNRESOLVED`, :data:`CLASS_NOT_OFFERED` or :data:`CLASS_TOO_DEEP`."""
        target = self._imports.resolve(origin, module)
        if target is None:
            return MODULE_UNRESOLVED
        found = self._offered.get((target.file_id, name))
        hops = 0
        while found is None and hops < MAX_REEXPORT_HOPS:
            followed = self._reexport(target, name)
            if followed is None:
                break
            target, name = followed
            found = self._offered.get((target.file_id, name))
            hops += 1
        if found is None:
            return CLASS_NOT_OFFERED
        if spent + found.depth > _MAX_CLASS_DEPTH:
            return CLASS_TOO_DEEP
        if found.base is None:
            return _Resolved(found.kind, found.depth, found.inits)
        deeper = self.resolve(target, found.base[0], found.base[1], spent + found.depth)
        if isinstance(deeper, str):
            return deeper
        return _Resolved(deeper.kind, found.depth + deeper.depth, found.inits + deeper.inits)

    def _reexport(self, package: FileRow, name: str) -> tuple[FileRow, str] | None:
        """The module and name a module's ``from module import name`` binds ``name`` to, when its
        export table says it does so unconditionally."""
        table = self._tables(package.file_id) if self._tables is not None else None
        if not isinstance(table, Mapping):
            return None
        names = table.get("names")
        conditional = table.get("conditional", [])
        if not isinstance(names, Mapping) or not isinstance(conditional, list):
            return None
        entry = names.get(name)
        if (
            name in conditional
            or not isinstance(entry, list)
            or len(entry) != 3
            or entry[0] != "import"
            or not isinstance(entry[1], str)
            or not entry[1]
            or not isinstance(entry[2], str)
        ):
            return None
        target = self._imports.resolve(package, entry[1])
        if target is None or target.file_id == package.file_id:
            return None
        return target, entry[2]

    def built(self, origin: FileRow, meta: Mapping[str, str]) -> _Resolved | str:
        """What a claim's ``module``, ``class``, ``depth`` and ``init`` -- a class another module
        defines, and the classes of ``origin`` above it -- prove, or why they prove nothing."""
        found = self.resolve(origin, meta.get("module", ""), meta.get("class", ""))
        if isinstance(found, str):
            return found
        here = meta.get("depth", "")
        if not here.isdigit() or found.depth + int(here) > _MAX_CLASS_DEPTH:
            return CLASS_TOO_DEEP
        inits = _init_list(meta.get("init")) + found.inits
        if not init_fits(found.kind, inits):
            return CLASS_INIT_UNPROVEN
        return _Resolved(found.kind, found.depth + int(here), inits)

    def owner_kind(self, origin: FileRow, raw: str) -> str | None:
        """The one application kind every class of an ``owner_classes`` list proves, else
        ``None``."""
        kinds: set[str] = set()
        for entry in _init_list(raw):
            if "kind" in entry:
                kinds.add(str(entry["kind"]))
                continue
            found = self.built(origin, {str(k): str(v) for k, v in entry.items()})
            if isinstance(found, str) or found.kind not in _APPLICATIONS:
                return None
            kinds.add(found.kind)
        return next(iter(kinds)) if len(kinds) == 1 else None


def _class_router(kind: str, inits: Sequence[Mapping[str, object]], raw: str | None) -> _Receiver:
    """A router or blueprint built from a class another module defines, as its construction
    (``ctor``) states it through the classes' own ``__init__``: usable only where the keywords
    that reach the framework's constructor say where it serves."""
    try:
        ctor = json.loads(raw or "{}")
    except ValueError:
        ctor = None
    if not isinstance(ctor, dict):
        return _Receiver(kind, None, False, ())
    positional = ctor.get("positional")
    keywords = [str(name) for name in ctor.get("keywords", []) if isinstance(name, str)]
    prefixes = ctor.get("prefixes") if isinstance(ctor.get("prefixes"), dict) else {}
    usable = isinstance(positional, int) and (bool(inits) or positional <= _PATH_POSITIONAL[kind])
    reaching = set(reaching_keywords(keywords, inits))
    named = _PREFIX_KEYWORDS[kind]
    if reaching & (_PATH_KEYWORDS[kind] - {named}):
        usable = False
    prefix: str | None = "" if kind == _FASTAPI_ROUTER else None
    if named in reaching:
        stated = prefixes.get(named)
        if not isinstance(stated, str) or (kind == _FASTAPI_ROUTER and not _fastapi_prefix(stated)):
            usable = False
        else:
            prefix = stated
    return _Receiver(kind, prefix, usable, ())


def _key(imports: _Imports, origin: FileRow, module: str | None, name: str) -> Key | None:
    if module is None:
        return origin.file_id, name
    target = imports.resolve(origin, module)
    return (target.file_id, name) if target is not None else None


def _child_key(
    imports: _Imports,
    tables: ExportTables | None,
    origin: FileRow,
    meta: Mapping[str, str],
    name: str,
) -> Key | None:
    """The child a mount claim names. A two-level child (``through``: ``head.through.name``
    after ``from module import head``) is the file two submodule hops down, only when each
    hop is proven by the export table of the package it is taken from (R2c-2); else none."""
    through = meta.get("through")
    if through is None:
        return _key(imports, origin, meta.get("module"), name)
    module, head = meta.get("module"), meta.get("head_import")
    if tables is None or not module or not head or not through:
        return None
    package = imports.resolve(origin, module)
    first = _submodule_hop(imports, tables, package, head, unbound_ok=True) if package else None
    second = _submodule_hop(imports, tables, first, through, unbound_ok=False) if first else None
    return (second.file_id, name) if second is not None else None


def _submodule_hop(
    imports: _Imports,
    tables: ExportTables,
    package: FileRow,
    attribute: str,
    *,
    unbound_ok: bool,
) -> FileRow | None:
    """The submodule ``attribute`` of ``package``, when the package's export table leaves its
    name to the import system: never conditional; unbound (first hop only, and only without a
    star import or a module ``__getattr__``) or bound by ``from . import attribute``."""
    table = tables(package.file_id)
    if not isinstance(table, Mapping):
        return None
    names = table.get("names")
    if not isinstance(names, Mapping):
        return None
    conditional = table.get("conditional", [])
    if not isinstance(conditional, list) or attribute in conditional:
        return None
    entry = names.get(attribute)
    if entry is None:
        if not unbound_ok or table.get("star") or table.get("getattr"):
            return None
    else:
        if not (
            isinstance(entry, list)
            and len(entry) == 3
            and entry[0] == "import"
            and isinstance(entry[1], str)
            and entry[2] == attribute
        ):
            return None
        bound_from = imports.resolve(package, entry[1])
        if bound_from is None or bound_from.file_id != package.file_id:
            return None
    return imports.submodule(package, attribute)


def _relative(claim: UnresolvedRefRecord) -> str | None:
    meta = _meta(claim)
    parts = json.loads(meta.get("path", "[]"))
    if not parts or any(part[0] != "t" for part in parts):
        return None
    path = http.route_path("".join(part[1] for part in parts) or "/")
    body = http.route_body(meta.get("method", ""), path) if path is not None else ""
    return body if body and http.canonical_route(body) is not None else None


class _Chains:
    """Where a receiver's routes are served: the mount chains that reach an application."""

    def __init__(
        self,
        receivers: Mapping[Key, _Receiver],
        mounts: Mapping[Key, Sequence[_Mount]],
        blocked: set[Key],
        app_mounts: Mapping[Key, Sequence[tuple[Key, str]]] | None = None,
    ) -> None:
        self._receivers = receivers
        self._mounts = mounts
        self._blocked = blocked
        self._app_mounts = app_mounts or {}

    def usable(self, key: Key) -> bool:
        receiver = self._receivers.get(key)
        return receiver is not None and receiver.usable and key not in self._blocked

    def mounted(
        self,
        key: Key,
        depth: int = 0,
        seen: frozenset[Key] | None = None,
        trace: _Trace | None = None,
    ) -> list[tuple[str, int]]:
        """``(prefix, root)`` such that a route path ``p`` on application ``key`` is also
        served at ``prefix + p`` by the application module ``root``: each proven mount of it on
        another application, then that application's own mounts in turn, for as long as the
        owner is a usable receiver. A parent that is a receiver but blocked contributes nothing;
        a factory's application, which is no receiver, ends the chain with its own file as
        root. An application already on the chain is never entered again."""
        if depth > MAX_DEPTH:
            if trace is not None:
                trace.deep = True
            return []
        visited = seen if seen is not None else frozenset({key})
        found: list[tuple[str, int]] = []
        for owner, prefix in self._app_mounts.get(key, ()):
            if owner in visited:
                continue
            if owner not in self._receivers:
                found.append((prefix, owner[0]))
                continue
            if not self.usable(owner):
                continue
            found.append((prefix, owner[0]))
            found.extend(
                (f"{base}{prefix}", root)
                for base, root in self.mounted(owner, depth + 1, visited | {owner}, trace)
            )
        return found

    def fastapi(
        self, key: Key, *, own_module: bool, depth: int = 0, trace: _Trace | None = None
    ) -> list[tuple[str, bool, int]]:
        """``(prefix, exact, root)`` such that a route path ``p`` on router ``key`` is served
        at ``prefix + p`` by the application module ``root``: the chain's prefixes and the
        router's own. The mounts its own module makes are left out at the first level when
        the route is in that module, which serves those itself."""
        receiver = self._receivers.get(key)
        if receiver is None:
            return []
        if depth > MAX_DEPTH:
            if trace is not None:
                trace.deep = True
            return []
        if not self.usable(key):
            return []
        own = receiver.prefix or ""
        found: list[tuple[str, bool, int]] = []
        if not own_module:
            for mount in receiver.mounts:
                found.append((f"{mount or ''}{own}", not mount and not own, key[0]))
        for mount in self._mounts.get(key, ()):
            if mount.call != "include_router":
                continue
            prefix = mount.prefix or ""
            if mount.owner_kind == _FASTAPI_APP:
                found.append((f"{prefix}{own}", not prefix and not own, mount.owner[0]))
            elif mount.owner_kind == _FASTAPI_ROUTER:
                for base, exact, root in self.fastapi(
                    mount.owner, own_module=False, depth=depth + 1, trace=trace
                ):
                    found.append((f"{base}{prefix}{own}", exact and not prefix and not own, root))
        return found

    def flask(self, key: Key, *, own_module: bool) -> list[tuple[str | None, int]]:
        """The prefix each mount on an application serves a blueprint's rules under -- the
        mount's ``url_prefix``, else the blueprint's own -- and that application's module."""
        receiver = self._receivers.get(key)
        if receiver is None or not self.usable(key):
            return []
        chosen: list[tuple[str | None, int]] = (
            [] if own_module else [(mount, key[0]) for mount in receiver.mounts]
        )
        chosen.extend(
            (mount.prefix, mount.owner[0])
            for mount in self._mounts.get(key, ())
            if mount.call == "register_blueprint" and mount.owner_kind == _FLASK_APP
        )
        return [
            (prefix if prefix is not None else receiver.prefix, root) for prefix, root in chosen
        ]


def _constant_value(
    imports: _Imports,
    constants: Mapping[int, Mapping[str, str]],
    composed: Mapping[int, Mapping[str, list[list[str]]]],
    origin: FileRow,
    module: str,
    name: str,
    hops_left: int = MAX_CONSTANT_HOPS,
    seen: frozenset[Key] = frozenset(),
    trace: _Trace | None = None,
) -> str | None:
    """The text of the string constant ``name`` of ``module``, as ``origin`` imports it.

    A literal constant is its text. A composed one is rebuilt from its pieces: an imported
    name in it is followed in turn, relative to the module that states it, through at most
    :data:`MAX_CONSTANT_HOPS` modules and never twice through the same constant. The text must
    be one a path could be made of, as the literal constants offered are.
    """
    target = imports.resolve(origin, module)
    if target is None:
        return None
    key = (target.file_id, name)
    if key in seen:
        if trace is not None:
            trace.cycle = True
        return None
    if hops_left == 0:
        if trace is not None:
            trace.hops = True
        return None
    literal = constants.get(target.file_id, {}).get(name)
    if literal is not None:
        return literal
    parts = composed.get(target.file_id, {}).get(name)
    if parts is None:
        return None
    text = ""
    for part in parts:
        if part[0] == "t":
            text += part[1]
            continue
        found = _constant_value(
            imports,
            constants,
            composed,
            target,
            part[1],
            part[2],
            hops_left - 1,
            seen | {key},
            trace,
        )
        if found is None:
            return None
        text += found
    return text if _path_like(text) else None


def _class_route(
    claim: UnresolvedRefRecord,
    found: _Resolved | str,
    imports: _Imports,
    constants: Mapping[int, Mapping[str, str]],
    composed: Mapping[int, Mapping[str, list[list[str]]]],
    by_id: Mapping[int, FileRow],
    trace: _Trace | None = None,
) -> tuple[str, list[str], dict[str, tuple[bool, frozenset[int]]]]:
    """A route on an application built from a class another module defines.

    Served at the application's root, by the module that builds it, when ``found`` -- what
    :meth:`_Classes.built` made of the class -- is an application of the route's family.
    Anything else leaves the route unserved, with the reason a diagnostic only.
    """
    meta = _meta(claim)
    origin = by_id.get(claim.file_id)
    if origin is None:
        return MODULE_UNRESOLVED, [], {}
    if isinstance(found, str):
        return found, [], {}
    kind = found.kind
    if kind not in _APPLICATIONS:
        return CLASS_NOT_AN_APPLICATION, [], {}
    if meta.get("family", "") not in {"either", _FAMILY.get(kind)}:
        return WRONG_KIND, [], {}
    path = ""
    for part in json.loads(meta.get("path", "[]")):
        if part[0] == "t":
            path += part[1]
            continue
        value = _constant_value(imports, constants, composed, origin, part[1], part[2], trace=trace)
        if value is None:
            return CONSTANT_UNRESOLVED, [], {}
        path += value
    if trace is not None:
        trace.path = path
    route = http.route_path(path) if path else None
    body = http.route_body(meta.get("method", ""), route) if route is not None else ""
    if not body or http.canonical_route(body) is None:
        return CLASS_NO_ROUTE, [], {}
    exact = meta.get("provenance") == EXACT
    return PROMOTED, [body], {body: (exact, frozenset({claim.file_id}))}


def _route(
    claim: UnresolvedRefRecord,
    imports: _Imports,
    receivers: Mapping[Key, _Receiver],
    constants: Mapping[int, Mapping[str, str]],
    composed: Mapping[int, Mapping[str, list[list[str]]]],
    chains: _Chains,
    by_id: Mapping[int, FileRow],
    trace: _Trace | None = None,
    key: Key | None = None,
) -> tuple[str, list[str], dict[str, tuple[bool, frozenset[int]]]]:
    """``key``: the receiver of the claim's own module it stands on, when the claim names none
    (a route on a router built from a class another module defines)."""
    meta = _meta(claim)
    origin = by_id.get(claim.file_id)
    if origin is None:
        return MODULE_UNRESOLVED, [], {}
    module = None if key is not None else meta.get("module")
    if key is None:
        key = _key(imports, origin, module, meta.get("router", ""))
    if key is None:
        return MODULE_UNRESOLVED, [], {}
    if trace is not None:
        trace.key = key
    receiver = receivers.get(key)
    if receiver is None:
        return NOT_DECLARED, [], {}
    family = meta.get("family", "")
    if family not in {"either", _FAMILY.get(receiver.kind)}:
        return WRONG_KIND, [], {}
    path = ""
    for part in json.loads(meta.get("path", "[]")):
        if part[0] == "t":
            path += part[1]
            continue
        value = _constant_value(imports, constants, composed, origin, part[1], part[2], trace=trace)
        if value is None:
            return CONSTANT_UNRESOLVED, [], {}
        path += value
    if trace is not None:
        trace.path = path
    # A literal route on a FastAPI application, whose own module's edge states it as written.
    served_here = meta.get("served_here") == "true"
    if not chains.usable(key):
        return (SERVED_HERE if served_here else UNREADABLE_MOUNT), [], {}
    literal = meta.get("provenance") == EXACT
    own_module = module is None
    served: list[tuple[str | None, bool, int]]
    if receiver.kind in _APPLICATIONS:
        served = [] if served_here else [(path, True, key[0])]
        if receiver.kind == _FASTAPI_APP and path.startswith("/"):
            served.extend(
                (f"{prefix}{path}", False, root)
                for prefix, root in chains.mounted(key, trace=trace)
            )
    elif receiver.kind == _FASTAPI_ROUTER:
        if path and not path.startswith("/"):
            if trace is not None:
                trace.unrooted = True
            return NOT_MOUNTED, [], {}
        served = [
            (f"{base}{path}", exact, root)
            for base, exact, root in chains.fastapi(key, own_module=own_module, trace=trace)
        ]
    else:
        served = [
            (flask_join(prefix, path), not prefix, root)
            for prefix, root in chains.flask(key, own_module=own_module)
        ]
    bodies: dict[str, tuple[bool, frozenset[int]]] = {}
    for full, exact, root in served:
        route = http.route_path(full) if full else None
        body = http.route_body(meta.get("method", ""), route) if route is not None else ""
        if not body or http.canonical_route(body) is None:
            continue
        was_exact, roots = bodies.get(body, (False, frozenset()))
        bodies[body] = (was_exact or (exact and literal), roots | {root})
    if bodies:
        return PROMOTED, sorted(bodies), bodies
    if served_here:
        return SERVED_HERE, [], {}
    if own_module and receiver.mounts:
        return SERVED_HERE, [], {}
    return NOT_MOUNTED, [], {}
