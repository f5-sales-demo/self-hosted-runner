#!/usr/bin/env python3
"""Run the shared ARC migration against private, local synthetic state."""

from __future__ import annotations

import argparse
import ast
import copy
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

MODE = {"mode": "offline-synthetic", "live_acceptance": False}
NAME = re.compile(r"example-[a-z0-9]+(?:-[a-z0-9]+)*")
PILOTS = ("example-socketless", "example-container-build")
ROLES = ("socketless", "container-build")
BOUNDARIES = {
    "prove-cleanup": "runners-removed",
    "uninstall-controller": "controller-removed",
    "remove-crds": "crds-removed",
    "install-crds": "crds-replaced",
}
FILES = ("manifest.json", "snapshot.json", "receipts.json", "state.json")
MAX_FILE = 2 * 1024 * 1024
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
PURE_MODELS = {
    "Blocked",
    "require",
    "canonical",
    "digest",
    "strict_json",
    "changed_crds",
    "wait_for_quiet",
    "upgrade_plan",
    "recovery_plan",
}
MODEL_DEFINITIONS_SHA256 = (
    "d8a1191682235d9c5a9082e796a55c1daf074a59cc8b9afee2082257e0d80832"
)


class Refusal(ValueError):
    """The local synthetic state does not permit this operation."""


def require(condition, message):
    if not condition:
        raise Refusal(message)


def example_name(value):
    return isinstance(value, str) and len(value) <= 63 and NAME.fullmatch(value)


def components(path):
    parts = path.split("/")
    require(
        parts[0] == "" and all(part not in ("", ".", "..") for part in parts[1:]),
        "use a canonical absolute path with no empty, dot, or parent components",
    )
    return parts[1:]


@contextmanager
def directory(parts):
    fd = os.open("/", DIRECTORY)
    try:
        for part in parts:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_regular(fd, name, *, private):
    # Opening a hostile FIFO must not block before the file type check.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode), "expected a regular file")
        if private:
            require(
                info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_nlink == 1,
                "scratch data must be owner-only 0600 files with one link",
            )
        require(info.st_size <= MAX_FILE, "file exceeds the offline size bound")
        data = stream.read(MAX_FILE + 1)
        require(len(data) <= MAX_FILE, "file exceeds the offline size bound")
        return data


def load_models():
    script = Path(__file__).absolute()
    with directory(components(str(script.parent))) as fd:
        companion = read_regular(fd, script.name, private=False)
        migration = read_regular(fd, "arc-migrate.py", private=False)
    with directory(components(str(script.parent.parent / "arc"))) as fd:
        toolchain = read_regular(fd, "migration-toolchain.json", private=False)

    # Compile only the reviewed definitions. An allowlist of names alone
    # cannot make a body safe.
    parsed = ast.parse(migration.decode("utf-8"), filename="arc-migrate.py")
    selected = [
        node
        for node in parsed.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        and node.name in PURE_MODELS
    ]
    require(
        len(selected) == len(PURE_MODELS)
        and {node.name for node in selected} == PURE_MODELS
        and all(not node.decorator_list for node in selected),
        "the source-local model contract changed",
    )
    lines = migration.split(b"\n")
    definitions = b"\n\n".join(
        b"\n".join(lines[node.lineno - 1 : node.end_lineno]) for node in selected
    )
    require(
        hashlib.sha256(definitions).hexdigest() == MODEL_DEFINITIONS_SHA256,
        "the reviewed source-local model definitions changed",
    )
    scope = {
        "json": json,
        "hashlib": hashlib,
        "pilot_releases": lambda: list(PILOTS),
    }
    exec(compile(definitions, "arc-migrate.py", "exec", dont_inherit=True), scope)
    pins = scope["strict_json"](toolchain)
    old = pins["arc"]["from_version"]
    new = pins["arc"]["to_version"]
    require(
        (old, new) == ("0.14.2", "0.15.1")
        and type(pins["arc"]["expected_changed_crds"]) is int
        and pins["arc"]["expected_changed_crds"] == 4,
        "the source-local migration versions or CRD count changed",
    )
    scope.update(TOOLCHAIN=pins, OLD=old, NEW=new)
    source = {
        name: hashlib.sha256(raw).hexdigest()
        for name, raw in (
            ("scripts/arc-offline-rehearsal.py", companion),
            ("scripts/arc-migrate.py", migration),
            ("arc/migration-toolchain.json", toolchain),
        )
    }
    return SimpleNamespace(
        **{name: scope[name] for name in PURE_MODELS},
        old=old,
        new=new,
        source=source,
    )


def make_fixture(scenario, model):
    require(scenario in {"normal", "drain-timeout"}, "unknown synthetic fixture")
    runner_rows = (
        (PILOTS[0], ROLES[0], 0, 8),
        (PILOTS[1], ROLES[1], 1, 2),
        ("example-alpha", "non-pilot", 2, 5),
        ("example-beta", "non-pilot", 0, 3),
        ("example-gamma", "non-pilot", 1, 4),
    )
    runners = {
        name: {"role": role, "identity": name + "-identity", "min": low, "max": high}
        for name, role, low, high in runner_rows
    }
    return {
        **MODE,
        "scenario": scenario,
        "target": "example-offline-fleet",
        "controller": "example-controller",
        "controller_identities": {
            model.old: "example-old-controller",
            model.new: "example-new-controller",
        },
        "runners": runners,
        "batches": [["example-alpha", "example-beta"], ["example-gamma"]],
        "crds": {
            version: {
                f"example-crd-{index}.actions.github.com": f"example-{version}-schema-{index}"
                for index in range(1, 5)
            }
            for version in ("old", "new")
        },
        "jobs": [
            {
                "id": "example-queued-job",
                "runner": PILOTS[0],
                "starts": 30,
                "finishes": 90,
            },
            {
                "id": "example-running-job",
                "runner": "example-alpha",
                "starts": 0,
                "finishes": 3600 if scenario == "drain-timeout" else 60,
            },
        ],
        "probes": {
            name: {"job": "passed", "registration": "removed"} for name in runners
        },
    }


def validate_fixture(fixture, model):
    defaults = make_fixture(fixture.get("scenario"), model)
    require(
        fixture.keys() == defaults.keys()
        and all(
            model.canonical(fixture[key]) == model.canonical(defaults[key])
            for key in (*MODE, "target", "controller")
        ),
        "foreign, live, or unexpected fixture fields",
    )
    controllers = fixture["controller_identities"]
    runners = fixture["runners"]
    require(
        isinstance(controllers, dict)
        and controllers.keys() == defaults["controller_identities"].keys()
        and isinstance(runners, dict)
        and runners.keys() == defaults["runners"].keys(),
        "unexpected synthetic controller or runner resources",
    )
    identities = list(controllers.values())
    for name, runner in runners.items():
        require(
            isinstance(runner, dict)
            and runner.keys() == defaults["runners"][name].keys()
            and runner["role"] == defaults["runners"][name]["role"]
            and type(runner["min"]) is int
            and type(runner["max"]) is int
            and 0 <= runner["min"] <= runner["max"] <= 100
            and runner["max"] > 0,
            "invalid synthetic runner role or bounded min/max",
        )
        identities.append(runner["identity"])
    require(
        all(map(example_name, identities)) and len(set(identities)) == len(identities),
        "invalid or duplicate synthetic identities",
    )
    batches = fixture["batches"]
    require(
        isinstance(batches, list)
        and batches
        and all(
            isinstance(batch, list) and batch and all(map(example_name, batch))
            for batch in batches
        ),
        "non-pilot batches must be explicit and nonempty",
    )
    members = [name for batch in batches for name in batch]
    require(
        len(members) == len(set(members))
        and set(members) == runners.keys() - set(PILOTS),
        "batches must cover each non-pilot once and exclude both pilots",
    )
    crds = fixture["crds"]
    require(
        isinstance(crds, dict)
        and crds.keys() == {"old", "new"}
        and all(
            isinstance(rows, dict)
            and rows.keys() == defaults["crds"][version].keys()
            and all(map(example_name, rows.values()))
            and len(set(rows.values())) == 4
            for version, rows in crds.items()
        ),
        "expected exactly four recognized synthetic CRD identities per version",
    )
    model.changed_crds(crds["old"], crds["new"])
    jobs = fixture["jobs"]
    require(isinstance(jobs, list) and len(jobs) == 2, "expected two synthetic jobs")
    for job in jobs:
        require(
            isinstance(job, dict)
            and job.keys() == {"id", "runner", "starts", "finishes"}
            and example_name(job["id"])
            and example_name(job["runner"])
            and job["runner"] in runners
            and type(job["starts"]) is int
            and type(job["finishes"]) is int
            and 0 <= job["starts"] < job["finishes"] <= 7200,
            "invalid synthetic job evidence",
        )
    require(
        {job["id"] for job in jobs} == {job["id"] for job in defaults["jobs"]}
        and sum(job["starts"] == 0 for job in jobs) == 1,
        "expected distinct queued and running jobs",
    )
    probes = fixture["probes"]
    require(
        isinstance(probes, dict)
        and probes.keys() == runners.keys()
        and all(
            isinstance(probe, dict)
            and probe.keys() == {"job", "registration"}
            and probe["job"] in ("passed", "failed")
            and probe["registration"] in ("removed", "retained")
            for probe in probes.values()
        ),
        "synthetic verification evidence is incomplete",
    )


def private_dir(fd):
    info = os.fstat(fd)
    require(
        info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
        "scratch root and its immediate parent must be owner-only 0700 directories",
    )
    return info


class Scratch:
    def __init__(self, fd, parent, name, path):
        self.fd = fd
        self.parent = parent
        self.name = name
        self.path = path
        self.info = private_dir(fd)
        self.identity = {
            "device": self.info.st_dev,
            "inode": self.info.st_ino,
            "path_sha256": hashlib.sha256(os.fsencode(path)).hexdigest(),
        }

    def check_entry(self):
        with directory(components(self.path)[:-1]) as parent:
            require(
                os.path.samestat(private_dir(parent), os.fstat(self.parent)),
                "scratch parent identity changed",
            )
            entry = os.stat(self.name, dir_fd=parent, follow_symlinks=False)
            require(
                os.path.samestat(entry, private_dir(self.fd)),
                "scratch root identity changed",
            )

    def list(self, allowed):
        self.check_entry()
        entries = set(os.listdir(self.fd))
        require(entries <= set(allowed), "unexpected entry in scratch root")
        for name in entries:
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_nlink == 1,
                "scratch data must be owner-only 0600 regular files with one link",
            )
        return entries

    def read(self, name, model):
        return model.strict_json(read_regular(self.fd, name, private=True))

    def write(self, name, value, model):
        self.check_entry()
        pending = name + ".pending"
        data = model.canonical(value) + b"\n"
        require(len(data) <= MAX_FILE, "file exceeds the offline size bound")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(pending, flags, 0o600, dir_fd=self.fd), "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        os.fsync(self.fd)

    def unlink(self, names):
        self.check_entry()
        for name in sorted(names):
            os.unlink(name, dir_fd=self.fd)
        os.fsync(self.fd)

    def remove(self):
        require(self.list(FILES) == set(FILES), "disposable checkpoint is incomplete")
        self.unlink(FILES)
        self.check_entry()
        os.rmdir(self.name, dir_fd=self.parent)
        os.fsync(self.parent)

    @contextmanager
    def attempt(self, name):
        self.check_entry()
        with open_scratch(self.fd, name, self.path + "/" + name, create=True) as root:
            yield root


@contextmanager
def open_scratch(parent, name, path, *, create):
    private_dir(parent)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            raise Refusal("scratch root already exists; select a new name") from None
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        if not create:
            # Creation publishes the initial log last, while holding its lock.
            try:
                os.stat("receipts.json", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                raise Refusal(
                    "scratch root is foreign or inspect did not complete"
                ) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another process owns this scratch root") from None
        if create:
            os.fchmod(fd, 0o700)
        root = Scratch(fd, parent, name, path)
        root.check_entry()
        if create:
            os.fsync(parent)
        yield root
    finally:
        os.close(fd)


@contextmanager
def scratch(path, *, create=False):
    *parent_parts, name = components(path)
    require(
        parent_parts and example_name(name), "scratch root must have an example-* name"
    )
    with directory(parent_parts) as parent:
        with open_scratch(parent, name, path, create=create) as root:
            yield root


def sealed(payload, model):
    return {
        **MODE,
        "payload": payload,
        "sha256": model.digest({**MODE, "payload": payload}),
    }


def unseal(document, model, label):
    require(
        isinstance(document, dict)
        and "payload" in document
        and model.canonical(document)
        == model.canonical(sealed(document["payload"], model)),
        f"{label} seal mismatch",
    )
    return document["payload"]


def runner_install(row, version):
    return {**row, "version": version}


def controller_install(fixture, version):
    return {
        "name": fixture["controller"],
        "version": version,
        "identity": fixture["controller_identities"][version],
    }


def initial_world(fixture, model):
    return {
        "controller": controller_install(fixture, model.old),
        "crds": fixture["crds"]["old"],
        "runners": {
            name: runner_install(row, model.old)
            for name, row in fixture["runners"].items()
        },
        "runner_resources": sorted(fixture["runners"]),
        "virtual_seconds": 0,
        "quiet": False,
        "verified": [],
        "fleet_verified": False,
    }


def prove_quiet(fixture, world, model):
    start = clock = world["virtual_seconds"]
    polls = 0

    def observe(_remaining):
        nonlocal polls
        polls += 1
        queued = sum(clock < job["starts"] for job in fixture["jobs"])
        running = sum(
            job["starts"] <= clock < job["finishes"] for job in fixture["jobs"]
        )
        return {"queued": queued, "running": running, "active_arc": running}

    def advance(seconds):
        nonlocal clock
        clock += seconds

    try:
        model.wait_for_quiet(observe, lambda: clock, advance)
    except model.Blocked as error:
        raise Refusal(
            f"{error} ({clock - start} virtual seconds, {polls} polls)"
        ) from None
    world["virtual_seconds"] = clock
    world["quiet"] = True
    return {"virtual_seconds_elapsed": clock - start, "polls": polls, "quiet": True}


def apply_step(action, world, fixture, model):
    step = action["step"]
    release = action.get("release")
    runners = world["runners"]
    controller = world["controller"]
    if step == "snapshot":
        return {"original_world_sha256": model.digest(world)}
    if step == "prove-quiet":
        return prove_quiet(fixture, world, model)
    if step == "uninstall-runner":
        require(
            world["quiet"]
            and runners.get(release)
            == runner_install(fixture["runners"][release], model.old)
            and world["runner_resources"] == sorted(runners),
            "runner removal requires quiet and the exact old runner identity and resources",
        )
        del runners[release]
        world["runner_resources"].remove(release)
    elif step == "prove-cleanup":
        require(
            world["quiet"] and not runners and not world["runner_resources"],
            "synthetic runner cleanup is incomplete",
        )
    elif step == "prove-safe-old-controller":
        require(
            world["quiet"]
            and controller == controller_install(fixture, model.old)
            and not runners
            and not world["runner_resources"],
            "old controller or runner cleanup drift",
        )
        require(world["crds"] == fixture["crds"]["old"], "old CRD identity drift")
    elif step == "uninstall-controller":
        require(
            world["quiet"]
            and release == fixture["controller"]
            and controller == controller_install(fixture, model.old)
            and world["crds"] == fixture["crds"]["old"]
            and not runners
            and not world["runner_resources"],
            "controller removal requires the exact old controller, CRDs, and runner cleanup",
        )
        world["controller"] = None
    elif step in {"remove-crds", "install-crds"}:
        require(
            world["quiet"]
            and controller is None
            and not runners
            and not world["runner_resources"],
            "CRD transitions require an empty synthetic ARC group",
        )
        if step == "remove-crds":
            require(world["crds"] == action["crds"], "unexpected CRD inventory")
            world["crds"] = {}
        else:
            generation = "old" if action["phase"] == "rollback" else "new"
            require(
                not world["crds"] and action["crds"] == fixture["crds"][generation],
                "CRD installation requires an empty group and the exact replacement inventory",
            )
            world["crds"] = action["crds"]
    elif step == "install-controller":
        version = action["version"]
        generation = "old" if version == model.old else "new"
        require(
            release == fixture["controller"]
            and controller is None
            and world["crds"] == fixture["crds"][generation]
            and not runners
            and not world["runner_resources"],
            "controller installation requires the matching CRD identities",
        )
        world["controller"] = controller_install(fixture, version)
    elif step == "install-runner":
        version = action["version"]
        original = fixture["runners"][release]
        expected = {**original, "min": 0} if version == model.new else original
        require(
            controller == controller_install(fixture, version)
            and release not in runners
            and world["runner_resources"] == sorted(runners)
            and action["runner"] == expected,
            "runner installation requires its versioned controller, exact bounds and identity, and an absent release",
        )
        if version == model.new and release not in PILOTS:
            require(
                set(PILOTS) <= set(world["verified"]), "both pilots must be verified"
            )
        runners[release] = runner_install(action["runner"], version)
        world["runner_resources"] = sorted(runners)
    elif step in {"verify-pilots", "verify-batch", "verify-fleet"}:
        return verify_step(action, world, fixture, model)
    elif step == "restore-bounds":
        row = action["runner"]
        require(
            world["fleet_verified"]
            and runners.get(release) == runner_install({**row, "min": 0}, model.new),
            "restoration requires the verified upgraded identity and recorded cap",
        )
        runners[release] = runner_install(row, model.new)
    elif step == "prove-original-bounds":
        version = model.old if action["phase"] == "rollback" else model.new
        require(
            controller == controller_install(fixture, version)
            and world["crds"]
            == fixture["crds"]["old" if version == model.old else "new"]
            and runners
            == {
                name: runner_install(row, version)
                for name, row in fixture["runners"].items()
            }
            and world["runner_resources"] == sorted(runners),
            "original bounds or expected identities were not restored",
        )
    else:
        raise Refusal("unknown synthetic step")
    return {}


def verify_step(action, world, fixture, model):
    require(
        world["controller"] == controller_install(fixture, model.new)
        and world["crds"] == fixture["crds"]["new"]
        and world["runner_resources"] == sorted(world["runners"]),
        "verification requires the exact upgraded controller, CRDs, and runner resources",
    )
    expected = {
        name: runner_install({**row, "min": 0}, model.new)
        for name, row in fixture["runners"].items()
    }
    if action["step"] == "verify-fleet":
        require(
            world["verified"] == sorted(fixture["runners"])
            and world["runners"] == expected,
            "every pilot and batch must be verified before fleet verification",
        )
        world["fleet_verified"] = True
        return {"verified": world["verified"]}
    releases = action["releases"]
    require(
        not (set(releases) & set(world["verified"]))
        and all(
            world["runners"].get(name) == expected[name]
            and fixture["probes"][name] == {"job": "passed", "registration": "removed"}
            for name in releases
        ),
        "synthetic probes or runner identity verification failed",
    )
    world["verified"] = sorted([*world["verified"], *releases])
    return {"synthetic_probes": {name: fixture["probes"][name] for name in releases}}


class Run:
    def __init__(self, root, manifest, model):
        self.root = root
        self.model = model
        self.manifest = manifest
        self.binding = model.digest(manifest)
        self.fixture = manifest["fixture"]
        self.world = initial_world(self.fixture, model)
        self.plan = [
            {"phase": "snapshot", "step": "snapshot"},
            *model.upgrade_plan(self.fixture),
        ]
        self.upgrade_index = 0
        self.rollback_steps = []
        self.rollback_index = 0
        self.recovery_from = None
        self.receipts = []
        self.has_snapshot = False
        self.pending = set()
        self.reconciled_phase = None

    @classmethod
    def create(cls, root, scenario, model):
        require(not root.list(()), "scratch root is not empty")
        fixture = make_fixture(scenario, model)
        validate_fixture(fixture, model)
        manifest = {
            "format": 1,
            "root": root.identity,
            "epoch": secrets.token_hex(16),
            "source": model.source,
            "fixture_sha256": model.digest(fixture),
            "fixture": fixture,
        }
        run = cls(root, manifest, model)
        root.write("manifest.json", sealed(manifest, model), model)
        root.write("state.json", run.checkpoint(), model)
        root.write("receipts.json", run.journal(), model)
        return run

    @classmethod
    def load(cls, root, model):
        entries = root.list(
            [
                *FILES,
                "snapshot.json.pending",
                "receipts.json.pending",
                "state.json.pending",
            ]
        )
        require(
            {"manifest.json", "state.json", "receipts.json"} <= entries,
            "scratch root is foreign or inspect did not complete",
        )
        manifest = unseal(root.read("manifest.json", model), model, "manifest")
        require(
            isinstance(manifest, dict)
            and manifest.keys()
            == {"format", "root", "epoch", "source", "fixture_sha256", "fixture"}
            and type(manifest["format"]) is int
            and manifest["format"] == 1
            and model.canonical(manifest["root"]) == model.canonical(root.identity)
            and isinstance(manifest["epoch"], str)
            and re.fullmatch(r"[0-9a-f]{32}", manifest["epoch"]),
            "foreign scratch root or invalid ownership epoch",
        )
        require(manifest["source"] == model.source, "source seal mismatch")
        fixture = manifest["fixture"]
        require(isinstance(fixture, dict), "invalid synthetic fixture")
        validate_fixture(fixture, model)
        require(
            model.digest(fixture) == manifest["fixture_sha256"]
            and model.canonical(fixture)
            == model.canonical(make_fixture(fixture["scenario"], model)),
            "fixture seal mismatch or fixture differs from the built-in scenario",
        )
        run = cls(root, manifest, model)
        receipt_log = unseal(root.read("receipts.json", model), model, "journal")
        require(
            isinstance(receipt_log, dict)
            and receipt_log.keys() == {"manifest_sha256", "receipts"}
            and receipt_log["manifest_sha256"] == run.binding
            and isinstance(receipt_log["receipts"], list),
            "journal is bound to a different manifest",
        )
        state = root.read("state.json", model)
        unseal(state, model, "state")
        if receipt_log["receipts"]:
            require("snapshot.json" in entries, "durable snapshot is missing")
        if "snapshot.json" in entries:
            require(
                model.canonical(root.read("snapshot.json", model))
                == model.canonical(run.snapshot()),
                "snapshot seal or original state mismatch",
            )
            run.has_snapshot = True

        previous = run.checkpoint()
        for receipt in receipt_log["receipts"]:
            require(isinstance(receipt, dict), "invalid phase receipt")
            if receipt.get("phase") == "rollback" and not run.rollback_steps:
                run.begin_rollback()
            action = run.next_action()
            require(action is not None, "unexpected receipt after completion")
            previous = run.checkpoint()
            run.record(action, replay=receipt)

        current = run.checkpoint()
        state_bytes = model.canonical(state)
        committed = state_bytes == model.canonical(current)
        require(
            committed or state_bytes == model.canonical(previous),
            "state is corrupt or differs from the current and preceding receipt",
        )
        allowed_pending = set()
        if not committed:
            allowed_pending.add("state.json.pending")
            run.reconciled_phase = run.receipts[-1]["phase"]
        elif not run.has_snapshot:
            allowed_pending.add("snapshot.json.pending")
        elif run.next_action() is not None:
            allowed_pending.add("receipts.json.pending")
        run.pending = entries - set(FILES)
        require(
            run.pending <= allowed_pending,
            "unexpected pending file for the sealed checkpoint",
        )
        return run

    def reconcile(self):
        # Partial writes are disposable only after a valid phase request.
        if self.pending:
            self.root.unlink(self.pending)
            self.pending.clear()
        if self.reconciled_phase is not None:
            self.root.write("state.json", self.checkpoint(), self.model)
            self.reconciled_phase = None

    def snapshot(self):
        return sealed(
            {
                "manifest_sha256": self.binding,
                "fixture_sha256": self.manifest["fixture_sha256"],
                "source": self.manifest["source"],
                "original": initial_world(self.fixture, self.model),
            },
            self.model,
        )

    def journal(self):
        return sealed(
            {"manifest_sha256": self.binding, "receipts": self.receipts}, self.model
        )

    def checkpoint(self):
        return sealed(
            {
                "manifest_sha256": self.binding,
                "sequence": len(self.receipts),
                "last_receipt_sha256": self.last_receipt(),
                "world": self.world,
            },
            self.model,
        )

    def last_receipt(self):
        return self.model.digest(self.receipts[-1]) if self.receipts else self.binding

    def boundary(self):
        if self.upgrade_index == 0 or self.rollback_steps:
            return None
        return BOUNDARIES.get(self.plan[self.upgrade_index - 1]["step"])

    def begin_rollback(self):
        self.recovery_from = self.boundary()
        require(
            self.recovery_from is not None,
            "rollback requires a recorded interruption boundary",
        )
        world = self.world
        releases = {name: row["version"] for name, row in world["runners"].items()}
        if world["controller"]:
            releases[world["controller"]["name"]] = world["controller"]["version"]
        self.rollback_steps = [
            {**action, "phase": "rollback"}
            for action in self.model.recovery_plan(
                self.fixture, releases, world["crds"]
            )
        ]

    def next_action(self):
        if self.rollback_steps:
            return (
                self.rollback_steps[self.rollback_index]
                if self.rollback_index < len(self.rollback_steps)
                else None
            )
        return (
            self.plan[self.upgrade_index]
            if self.upgrade_index < len(self.plan)
            else None
        )

    def record(self, action, *, replay=None):
        world = copy.deepcopy(self.world)
        evidence = apply_step(action, world, self.fixture, self.model)
        receipt = {
            **MODE,
            "manifest_sha256": self.binding,
            "sequence": len(self.receipts) + 1,
            "previous_sha256": self.last_receipt(),
            "phase": action["phase"],
            "action": action,
            "evidence": evidence,
            "world_sha256": self.model.digest(world),
        }
        if replay is not None:
            require(
                self.model.canonical(replay) == self.model.canonical(receipt),
                "duplicate, out-of-order, corrupt, or foreign receipt",
            )
        self.receipts.append(receipt)
        self.world = world
        if action["phase"] == "rollback":
            self.rollback_index += 1
        else:
            self.upgrade_index += 1
        if replay is None:
            # The journal commits first. A crash with its final receipt ahead
            # of state by exactly one is reconciled against deterministic replay.
            self.root.write("receipts.json", self.journal(), self.model)
            self.root.write("state.json", self.checkpoint(), self.model)

    def advance(self, phase, stop_after=None):
        if phase == "rollback" and not self.rollback_steps:
            self.begin_rollback()
        if stop_after and self.boundary() == stop_after:
            self.reconcile()
            return
        if stop_after:
            require(
                not self.rollback_steps
                and any(
                    action["phase"] == phase
                    and BOUNDARIES.get(action["step"]) == stop_after
                    for action in self.plan[self.upgrade_index :]
                ),
                "requested interruption boundary has already passed or is outside this phase",
            )
        action = self.next_action()
        if action is None or action["phase"] != phase:
            require(
                not stop_after
                and self.receipts
                and self.receipts[-1]["phase"] == phase
                and (
                    phase in {"snapshot", "drain", "resume", "rollback"}
                    or phase == self.reconciled_phase
                ),
                f"wrong prior phase; next phase is {action['phase'] if action else 'complete'}",
            )
            self.reconcile()
            return
        self.reconcile()
        if phase == "snapshot" and not self.has_snapshot:
            self.root.write("snapshot.json", self.snapshot(), self.model)
            self.has_snapshot = True
        while action and action["phase"] == phase:
            self.record(action)
            if stop_after and self.boundary() == stop_after:
                return
            action = self.next_action()

    def result(self, phase):
        action = self.next_action()
        return {
            **MODE,
            "phase": phase,
            "scenario": self.fixture["scenario"],
            "manifest_sha256": self.binding,
            "receipt_count": len(self.receipts),
            "boundary": self.boundary(),
            "recovery_from": self.recovery_from,
            "next_phase": action["phase"] if action else None,
            "virtual_seconds": self.world["virtual_seconds"],
        }


def run_case(run, boundary):
    run.advance("snapshot")
    run.advance("drain")
    for step, interruption in BOUNDARIES.items():
        phase = "reinstall" if step == "install-crds" else "teardown"
        run.advance(phase, interruption)
        run = Run.load(run.root, run.model)
        require(
            run.boundary() == interruption,
            "failed to reopen the requested interruption checkpoint",
        )
        if interruption == boundary:
            run.advance("rollback")
            run.advance("rollback")
            break
    else:
        while run.next_action() and run.next_action()["phase"] in {
            "reinstall",
            "verify",
        }:
            run.advance(run.next_action()["phase"])
        run = Run.load(run.root, run.model)
        run.advance("resume")
        run.advance("resume")
    run = Run.load(run.root, run.model)
    require(run.next_action() is None, "synthetic rehearsal did not complete")
    original = initial_world(run.fixture, run.model)
    world = run.world
    matches_original = {
        "controller": world["controller"] == original["controller"],
        "crds": world["crds"] == original["crds"],
        "runner_configuration": {
            name: {key: value for key, value in row.items() if key != "version"}
            for name, row in world["runners"].items()
        }
        == run.fixture["runners"],
        "versioned_runners": world["runners"] == original["runners"],
    }
    return {
        **MODE,
        "from_boundary": boundary,
        "controller": world["controller"],
        "crds_sha256": run.model.digest(world["crds"]),
        "runners_sha256": run.model.digest(world["runners"]),
        "matches_original": matches_original,
        "receipt_count": len(run.receipts),
        "virtual_seconds": run.world["virtual_seconds"],
        "verified": run.world["verified"],
    }


def rehearse(root, model):
    runs = {}
    for boundary in (None, *BOUNDARIES.values()):
        case = "upgrade" if boundary is None else boundary
        with root.attempt("example-" + case) as attempt:
            runs[case] = run_case(Run.create(attempt, "normal", model), boundary)
            attempt.remove()
    with root.attempt("example-drain-timeout") as attempt:
        timed = Run.create(attempt, "drain-timeout", model)
        timed.advance("snapshot")
        try:
            timed.advance("drain")
        except Refusal as error:
            require(
                str(error)
                == "quiet was not established within 60 minutes (3600 virtual seconds, 120 polls)",
                "unexpected synthetic drain failure",
            )
        else:
            raise Refusal("timeout fixture unexpectedly drained")
        timed = Run.load(attempt, model)
        require(
            len(timed.receipts) == 1 and timed.next_action()["phase"] == "drain",
            "the aborted drain changed the checkpoint",
        )
        attempt.remove()

    fixture = make_fixture("normal", model)
    summary = sealed(
        {
            "owner": "example-offline-operator",
            "purpose": "shared ARC migration offline source readiness",
            "release_condition": "Retain until local source review is complete",
            "source": model.source,
            "fixture_sha256": {
                scenario: model.digest(make_fixture(scenario, model))
                for scenario in ("normal", "drain-timeout")
            },
            "original_controller": controller_install(fixture, model.old),
            "original_crds": fixture["crds"]["old"],
            "original_runners": fixture["runners"],
            "cases": runs,
            "aborted_drain": {
                **MODE,
                "checkpoint": "snapshot",
                "virtual_seconds": 3600,
                "polls": 120,
            },
        },
        model,
    )
    require(not root.list(()), "disposable rehearsal attempts remain")
    root.write("summary.json", summary, model)
    return summary


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refusal(message)


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    phases = parser.add_subparsers(dest="phase", required=True, parser_class=Parser)
    for phase in (
        "inspect",
        "snapshot",
        "drain",
        "teardown",
        "reinstall",
        "verify",
        "resume",
        "rollback",
        "rehearse",
    ):
        sub = phases.add_parser(phase, allow_abbrev=False)
        sub.add_argument(
            "--root", required=True, help="absolute path under a private scratch parent"
        )
        if phase == "inspect":
            sub.add_argument(
                "--scenario", choices=("normal", "drain-timeout"), default="normal"
            )
        if phase == "teardown":
            sub.add_argument("--stop-after", choices=tuple(BOUNDARIES.values())[:3])
        if phase == "reinstall":
            sub.add_argument("--stop-after", choices=("crds-replaced",))

    model = None
    try:
        args = parser.parse_args(argv)
        model = load_models()
        create = args.phase in {"inspect", "rehearse"}
        with scratch(args.root, create=create) as root:
            if args.phase == "rehearse":
                result = rehearse(root, model)
            elif args.phase == "inspect":
                run = Run.create(root, args.scenario, model)
                result = {**run.result(args.phase), "fixture": run.fixture}
            else:
                run = Run.load(root, model)
                run.advance(args.phase, getattr(args, "stop_after", None))
                result = run.result(args.phase)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        SyntaxError,
    ) as error:
        safe = isinstance(error, Refusal) or (
            model and isinstance(error, model.Blocked)
        )
        message = (
            str(error) if safe else "invalid local path, file, or synthetic model data"
        )
        print(
            json.dumps({**MODE, "status": "refused", "reason": message}),
            file=sys.stderr,
        )
        return 2
    print(model.canonical(result).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
