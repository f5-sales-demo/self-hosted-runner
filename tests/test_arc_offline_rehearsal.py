"""Focused tests for the local synthetic ARC companion."""

import contextlib
import copy
import io
import json
import os
import runpy
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "arc-offline-rehearsal.py"
COMPANION = SimpleNamespace(**runpy.run_path(str(SCRIPT)))
TASK_DIR = SCRIPT.parents[2] / "offline-companion-task"


class OfflineRehearsalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = COMPANION.load_models()

    def setUp(self):
        parent = TASK_DIR if TASK_DIR.is_dir() else None
        temporary = tempfile.TemporaryDirectory(prefix="offline-test-", dir=parent)
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "example-run"

    def call(self, phase, *options, root=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = COMPANION.main([phase, "--root", str(root or self.root), *options])
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        result = json.loads(out.getvalue() if code == 0 else err.getvalue())
        self.assertEqual(result["mode"], "offline-synthetic")
        self.assertIs(result["live_acceptance"], False)
        return result

    def reach(self, boundary):
        self.call("inspect")
        self.call("snapshot")
        self.call("drain")
        if boundary == "crds-replaced":
            self.call("teardown")
            result = self.call("reinstall", "--stop-after", boundary)
        else:
            result = self.call("teardown", "--stop-after", boundary)
        self.assertEqual(result["boundary"], boundary)

    def read(self, name):
        return json.loads((self.root / name).read_bytes())

    def put(self, name, value):
        (self.root / name).write_bytes(self.model.canonical(value) + b"\n")

    def change(self, name, edit, *, reseal=True):
        document = self.read(name)
        edit(document["payload"])
        if reseal:
            document = COMPANION.sealed(document["payload"], self.model)
        self.put(name, document)

    def receipts(self):
        return self.read("receipts.json")["payload"]["receipts"]

    def test_normal_upgrade_and_exact_bounds_restoration(self):
        self.reach("crds-removed")
        self.call("resume", code=2)
        self.call("reinstall")
        state = self.read("state.json")["payload"]["world"]
        self.assertEqual(set(state["runners"]), set(COMPANION.PILOTS))
        self.assertEqual({row["min"] for row in state["runners"].values()}, {0})
        self.assertEqual({row["max"] for row in state["runners"].values()}, {2, 8})
        self.assertEqual(self.call("verify")["next_phase"], "reinstall")
        for next_phase in ("reinstall", "resume"):
            self.call("reinstall")
            self.assertEqual(self.call("verify")["next_phase"], next_phase)
        original = self.read("snapshot.json")["payload"]["original"]["runners"]
        self.assertEqual(original["example-alpha"]["min"], 2)
        self.assertEqual(original["example-container-build"]["min"], 1)
        self.assertEqual(
            self.read("state.json")["payload"]["world"]["runners"],
            {
                name: {**row, "min": 0, "version": self.model.new}
                for name, row in original.items()
            },
        )
        receipt_count = self.call("resume")["receipt_count"]
        self.assertEqual(self.call("resume")["receipt_count"], receipt_count)
        fixture = COMPANION.make_fixture("normal", self.model)
        world = self.read("state.json")["payload"]["world"]
        self.assertEqual(
            world["runners"],
            {
                name: {**row, "version": self.model.new}
                for name, row in fixture["runners"].items()
            },
        )
        self.assertEqual(world["crds"], fixture["crds"]["new"])
        self.assertEqual(
            world["controller"]["identity"],
            fixture["controller_identities"][self.model.new],
        )
        actions = [receipt["action"]["step"] for receipt in self.receipts()]
        self.assertLess(
            actions.index("prove-cleanup"), actions.index("uninstall-controller")
        )
        self.assertLess(
            actions.index("uninstall-controller"), actions.index("remove-crds")
        )
        self.assertLess(actions.index("remove-crds"), actions.index("install-crds"))
        self.assertLess(actions.index("verify-fleet"), actions.index("restore-bounds"))
        self.assertEqual(actions.count("uninstall-runner"), len(fixture["runners"]))
        self.assertEqual(actions.count("restore-bounds"), len(fixture["runners"]))

    def test_rollback_runners_removed(self):
        self.assert_recovery("runners-removed", obsolete_crds=False, controller=False)

    def test_rollback_controller_removed(self):
        self.assert_recovery("controller-removed", obsolete_crds=False, controller=True)

    def test_rollback_crds_removed(self):
        self.assert_recovery("crds-removed", obsolete_crds=True, controller=True)

    def test_rollback_crds_replaced(self):
        self.assert_recovery("crds-replaced", obsolete_crds=True, controller=True)

    def assert_recovery(self, boundary, *, obsolete_crds, controller):
        self.reach(boundary)
        receipt_count = len(self.receipts())
        result = self.call("rollback")
        self.assertIsNone(result["next_phase"])
        self.assertEqual(result["recovery_from"], boundary)
        before = (self.root / "receipts.json").read_bytes()
        self.call("rollback")
        self.assertEqual((self.root / "receipts.json").read_bytes(), before)
        world = self.read("state.json")["payload"]["world"]
        original = self.read("snapshot.json")["payload"]["original"]
        for key in ("runners", "controller", "crds", "runner_resources"):
            self.assertEqual(world[key], original[key])
        recovery = [
            receipt["action"]["step"] for receipt in self.receipts()[receipt_count:]
        ]
        expected = ["prove-quiet"]
        expected.append("prove-cleanup" if controller else "prove-safe-old-controller")
        if boundary == "crds-replaced":
            expected.append("remove-crds")
        if obsolete_crds:
            expected.append("install-crds")
        if controller:
            expected.append("install-controller")
        expected.extend(["install-runner"] * len(original["runners"]))
        expected.append("prove-original-bounds")
        self.assertEqual(recovery, expected)
        self.call("resume", code=2)

    def test_full_rehearsal_retains_only_deterministic_summary(self):
        with (
            mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess")),
            mock.patch("socket.socket", side_effect=AssertionError("network")),
            mock.patch("time.sleep", side_effect=AssertionError("real sleep")),
        ):
            summary = self.call("rehearse")
            self.assertEqual(
                summary, self.call("rehearse", root=self.parent / "example-second")
            )
        self.assertEqual(summary, self.read("summary.json"))
        self.assertEqual(set(os.listdir(self.root)), {"summary.json"})
        payload = summary["payload"]
        cases = payload["cases"]
        self.assertEqual(set(cases), {"upgrade", *COMPANION.BOUNDARIES.values()})
        fixture = COMPANION.make_fixture("normal", self.model)
        receipt_counts = {
            "upgrade": 27,
            "runners-removed": 16,
            "controller-removed": 18,
            "crds-removed": 20,
            "crds-replaced": 22,
        }
        for case, result in cases.items():
            with self.subTest(case=case):
                recovered = case != "upgrade"
                version = self.model.new if case == "upgrade" else self.model.old
                crds = fixture["crds"]["new" if case == "upgrade" else "old"]
                self.assertEqual(result["controller"]["version"], version)
                self.assertEqual(
                    result["controller"]["identity"],
                    fixture["controller_identities"][version],
                )
                self.assertEqual(result["from_boundary"], case if recovered else None)
                self.assertEqual(
                    result["matches_original"],
                    {
                        "controller": recovered,
                        "crds": recovered,
                        "runner_configuration": True,
                        "versioned_runners": recovered,
                    },
                )
                self.assertEqual(result["crds_sha256"], self.model.digest(crds))
                self.assertEqual(
                    result["runners_sha256"],
                    self.model.digest(
                        {
                            name: {**row, "version": version}
                            for name, row in fixture["runners"].items()
                        }
                    ),
                )
                self.assertEqual(result["receipt_count"], receipt_counts[case])
                self.assertEqual(result["virtual_seconds"], 90)
        self.assertEqual(cases["upgrade"]["verified"], sorted(fixture["runners"]))
        self.assertEqual(payload["aborted_drain"]["virtual_seconds"], 3600)
        self.assertEqual(payload["aborted_drain"]["polls"], 120)
        self.assertEqual(payload["original_runners"], fixture["runners"])
        self.assertEqual(payload["original_crds"], fixture["crds"]["old"])
        self.assertTrue(payload["owner"].startswith("example-"))
        self.assertTrue(payload["purpose"])
        self.assertTrue(payload["release_condition"])
        self.assertNotIn(str(self.parent), json.dumps(summary))

    def test_drain_timeout_preserves_verified_snapshot(self):
        self.call("inspect", "--scenario", "drain-timeout")
        self.call("snapshot")
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        with mock.patch("time.sleep", side_effect=AssertionError("real sleep")):
            error = self.call("drain", code=2)
        self.assertIn("3600 virtual seconds, 120 polls", error["reason"])
        self.assertEqual(
            before, {path.name: path.read_bytes() for path in self.root.iterdir()}
        )
        self.call("teardown", code=2)

    def test_out_of_order_cli_commands_do_not_mutate_model(self):
        self.call("inspect")
        before = (self.root / "state.json").read_bytes()
        for phase in ("drain", "teardown", "reinstall", "verify", "resume", "rollback"):
            with self.subTest(phase=phase):
                self.call(phase, code=2)
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.call("snapshot")
        self.assertEqual(self.call("snapshot")["receipt_count"], 1)

    def test_request_to_rewind_boundary_is_refused_without_mutation(self):
        self.reach("controller-removed")
        before = (self.root / "receipts.json").read_bytes()
        self.call("teardown", "--stop-after", "runners-removed", code=2)
        self.assertEqual((self.root / "receipts.json").read_bytes(), before)
        self.call("teardown", "--stop-after", "crds-removed")

    def test_missed_pilot_verification_blocks_batches(self):
        fixture = COMPANION.make_fixture("normal", self.model)
        fixture["probes"][COMPANION.PILOTS[1]]["registration"] = "retained"
        with mock.patch.dict(
            COMPANION.Run.create.__globals__,
            make_fixture=lambda *_: copy.deepcopy(fixture),
        ):
            self.call("inspect")
            for phase in ("snapshot", "drain", "teardown", "reinstall"):
                self.call(phase)
            self.assertIn("verification failed", self.call("verify", code=2)["reason"])
            count = len(self.receipts())
            self.call("reinstall", code=2)
            self.assertEqual(len(self.receipts()), count)
            world = self.read("state.json")["payload"]["world"]
            self.assertEqual(set(world["runners"]), set(COMPANION.PILOTS))
            self.assertFalse(world["verified"])

    def test_invalid_limits_including_unbounded_zero_maximum(self):
        for low, high in ((0, 0), (-1, 2), (4, 2), (True, 2), (0, 101), (0, "2")):
            with self.subTest(low=low, high=high):
                fixture = COMPANION.make_fixture("normal", self.model)
                fixture["runners"][COMPANION.PILOTS[0]].update(min=low, max=high)
                with self.assertRaisesRegex(COMPANION.Refusal, "min/max"):
                    COMPANION.validate_fixture(fixture, self.model)

    def test_invalid_batch_coverage(self):
        for batches in (
            [["example-alpha", "example-alpha", "example-beta", "example-gamma"]],
            [["example-alpha", "example-gamma"]],
            [["example-alpha", "example-beta", "example-gamma", COMPANION.PILOTS[0]]],
            [[], ["example-alpha", "example-beta", "example-gamma"]],
        ):
            with self.subTest(batches=batches):
                fixture = COMPANION.make_fixture("normal", self.model)
                fixture["batches"] = batches
                with self.assertRaisesRegex(COMPANION.Refusal, "batch"):
                    COMPANION.validate_fixture(fixture, self.model)

    def test_invalid_crd_inventory(self):
        fixture = COMPANION.make_fixture("normal", self.model)
        fixture["crds"]["old"]["example-extra.actions.github.com"] = (
            "example-extra-schema"
        )
        with self.assertRaisesRegex(COMPANION.Refusal, "CRD"):
            COMPANION.validate_fixture(fixture, self.model)

    def test_duplicate_runner_identity(self):
        fixture = COMPANION.make_fixture("normal", self.model)
        fixture["runners"][COMPANION.PILOTS[0]]["identity"] = fixture["runners"][
            COMPANION.PILOTS[1]
        ]["identity"]
        with self.assertRaisesRegex(COMPANION.Refusal, "identities"):
            COMPANION.validate_fixture(fixture, self.model)

    def test_unknown_or_live_fixture_fields_even_when_resealed(self):
        self.call("inspect")
        self.change(
            "manifest.json",
            lambda payload: payload["fixture"].update(kubeconfig="example-live"),
        )
        self.assertIn("foreign, live", self.call("snapshot", code=2)["reason"])

    def test_foreign_target_marker_even_when_resealed(self):
        self.call("inspect")
        self.change(
            "manifest.json",
            lambda payload: payload["fixture"].update(target="example-other-fleet"),
        )
        self.assertIn("foreign, live", self.call("snapshot", code=2)["reason"])

    def test_corrupt_fixture_even_when_manifest_resealed(self):
        self.call("inspect")

        def corrupt(payload):
            payload["fixture"]["runners"]["example-alpha"]["min"] = 1
            payload["fixture_sha256"] = self.model.digest(payload["fixture"])

        self.change("manifest.json", corrupt)
        self.assertIn("fixture seal", self.call("snapshot", code=2)["reason"])
        self.assertFalse((self.root / "snapshot.json").exists())

    def test_wrong_manifest_seal_is_refused(self):
        self.call("inspect")
        self.change(
            "manifest.json",
            lambda payload: payload.update(epoch="0" * 32),
            reseal=False,
        )
        self.assertIn("manifest seal", self.call("snapshot", code=2)["reason"])

    def test_wrong_source_seal_is_refused(self):
        self.call("inspect")
        read = COMPANION.read_regular

        def modify(fd, name, *, private):
            data = read(fd, name, private=private)
            return data + b"\n# changed source\n" if name == "arc-migrate.py" else data

        with mock.patch.dict(COMPANION.load_models.__globals__, read_regular=modify):
            self.assertIn("source seal", self.call("snapshot", code=2)["reason"])
        self.assertFalse((self.root / "snapshot.json").exists())

    def test_changed_local_model_body_and_decorator_are_refused_before_execution(self):
        read = COMPANION.read_regular
        migrations = (
            (b"def canonical(value):", b"@unexpected\ndef canonical(value):"),
            (
                b"def canonical(value):\n",
                b"def canonical(value):\n    raise AssertionError('unexpected body')\n",
            ),
        )
        for old, new in migrations:
            with self.subTest(new=new):

                def corrupt(fd, name, *, private):
                    data = read(fd, name, private=private)
                    return (
                        data.replace(old, new, 1) if name == "arc-migrate.py" else data
                    )

                with mock.patch.dict(
                    COMPANION.load_models.__globals__,
                    read_regular=corrupt,
                    exec=mock.Mock(),
                ) as scope:
                    error = self.call("inspect", code=2)
                    self.assertIn("source-local model", error["reason"])
                    scope["exec"].assert_not_called()
                self.assertFalse(self.root.exists())

    def test_unselected_connected_code_never_executes(self):
        read = COMPANION.read_regular

        def add_top_level(fd, name, *, private):
            data = read(fd, name, private=private)
            if name == "arc-migrate.py":
                data += b"\nraise AssertionError('unexpected top-level code')\n"
            return data

        with mock.patch.dict(
            COMPANION.load_models.__globals__, read_regular=add_top_level
        ):
            self.call("inspect")
            self.call("snapshot")

    def test_snapshot_tamper_even_when_resealed_blocks_drain(self):
        self.call("inspect")
        self.call("snapshot")
        self.change(
            "snapshot.json", lambda payload: payload["original"]["crds"].clear()
        )
        self.assertIn("snapshot seal", self.call("drain", code=2)["reason"])
        (self.root / "snapshot.json").unlink()
        self.assertIn("snapshot is missing", self.call("drain", code=2)["reason"])

    def test_unexpected_resources_in_state_even_when_resealed(self):
        self.call("inspect")
        self.call("snapshot")
        self.change(
            "state.json",
            lambda payload: payload["world"]["runner_resources"].append(
                "example-foreign"
            ),
        )
        self.assertIn("state is corrupt", self.call("drain", code=2)["reason"])

    def test_bad_state_and_journal_seals_preserve_a_valid_pending_write(self):
        self.call("inspect")
        pending = self.root / "snapshot.json.pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b'{"partial":')
        for name, label in (("state.json", "state"), ("receipts.json", "journal")):
            with self.subTest(name=name):
                original = self.read(name)
                altered = {**original, "sha256": "0" * 64}
                self.put(name, altered)
                self.assertIn(label + " seal", self.call("snapshot", code=2)["reason"])
                self.assertEqual(pending.read_bytes(), b'{"partial":')
                self.assertFalse((self.root / "snapshot.json").exists())
                self.put(name, original)
        self.call("snapshot")
        self.assertFalse(pending.exists())

    def test_corrupt_json_and_duplicate_fields_are_refused(self):
        self.call("inspect")
        manifest = (self.root / "manifest.json").read_bytes()
        for raw in (
            b'{"payload":',
            manifest.replace(b'"mode":', b'"mode":true,"mode":', 1),
        ):
            with self.subTest(raw=raw[:40]):
                (self.root / "manifest.json").write_bytes(raw)
                self.call("snapshot", code=2)

    def test_duplicate_and_out_of_order_receipts_are_refused(self):
        self.call("inspect")
        self.call("snapshot")
        self.call("drain")
        receipts = self.receipts()
        for malformed in ([receipts[0], *receipts], receipts[::-1], [receipts[1]]):
            with self.subTest(sequences=[item["sequence"] for item in malformed]):
                self.change(
                    "receipts.json", lambda payload: payload.update(receipts=malformed)
                )
                self.assertIn("out-of-order", self.call("teardown", code=2)["reason"])

    def test_foreign_manifest_binding_on_receipt_is_refused(self):
        self.call("inspect")
        self.call("snapshot")
        self.change(
            "receipts.json",
            lambda payload: payload["receipts"][0].update(manifest_sha256="0" * 64),
        )
        self.assertIn("foreign receipt", self.call("drain", code=2)["reason"])

    def test_more_than_one_receipt_ahead_is_refused(self):
        self.call("inspect")
        old_state = self.read("state.json")
        self.call("snapshot")
        self.call("drain")
        self.put("state.json", old_state)
        self.assertIn("state is corrupt", self.call("teardown", code=2)["reason"])

    def test_reconciles_crash_between_receipt_and_state_on_teardown(self):
        self.call("inspect")
        self.call("snapshot")
        self.call("drain")
        prior = self.read("state.json")
        write = COMPANION.Scratch.write

        def crash(root, name, value, model):
            if name == "state.json":
                pending = root.path + "/state.json.pending"
                with os.fdopen(
                    os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as f:
                    f.write(b'{"partial":')
                raise OSError("simulated interrupted write")
            return write(root, name, value, model)

        with mock.patch.object(COMPANION.Scratch, "write", crash):
            self.call("teardown", code=2)
        self.assertEqual(self.read("state.json"), prior)
        self.assertEqual(self.receipts()[-1]["action"]["step"], "uninstall-runner")
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        self.assertIn("wrong prior phase", self.call("reinstall", code=2)["reason"])
        self.assertEqual(
            before, {path.name: path.read_bytes() for path in self.root.iterdir()}
        )
        self.call("teardown", "--stop-after", "runners-removed")
        self.assertFalse((self.root / "state.json.pending").exists())
        removed = [
            receipt["action"]["release"]
            for receipt in self.receipts()
            if receipt["action"]["step"] == "uninstall-runner"
        ]
        self.assertEqual(len(removed), 5)
        self.assertEqual(len(set(removed)), 5)

    def test_reuses_durable_snapshot_when_receipt_write_was_interrupted(self):
        self.call("inspect")
        write = COMPANION.Scratch.write

        def crash(root, name, value, model):
            if name == "receipts.json":
                raise OSError("simulated interruption after the snapshot")
            return write(root, name, value, model)

        with mock.patch.object(COMPANION.Scratch, "write", crash):
            self.call("snapshot", code=2)
        info = (self.root / "snapshot.json").stat()
        self.assertEqual(self.call("snapshot")["receipt_count"], 1)
        self.assertEqual((self.root / "snapshot.json").stat().st_ino, info.st_ino)

    def test_reconciles_pilot_receipt_before_the_first_batch(self):
        self.reach("crds-replaced")
        self.call("reinstall")
        write = COMPANION.Scratch.write

        def crash(root, name, value, model):
            if name == "state.json":
                raise OSError("simulated interruption after pilot verification")
            return write(root, name, value, model)

        with mock.patch.object(COMPANION.Scratch, "write", crash):
            self.call("verify", code=2)
        before = self.receipts()
        self.assertEqual(before[-1]["action"]["step"], "verify-pilots")
        self.assertEqual(self.read("state.json")["payload"]["world"]["verified"], [])
        self.assertEqual(self.call("verify")["next_phase"], "reinstall")
        self.assertEqual(self.receipts(), before)
        self.call("reinstall")
        self.assertEqual(self.receipts()[: len(before)], before)

    def test_reconciles_final_rollback_receipt_without_reinstalling(self):
        self.reach("crds-replaced")
        write = COMPANION.Scratch.write

        def crash(root, name, value, model):
            if name == "state.json" and value["payload"]["sequence"] == len(
                self.receipts()
            ):
                last = self.receipts()[-1]
                if (
                    last["phase"] == "rollback"
                    and last["action"]["step"] == "prove-original-bounds"
                ):
                    raise OSError("simulated crash after final recovery receipt")
            return write(root, name, value, model)

        with mock.patch.object(COMPANION.Scratch, "write", crash):
            self.call("rollback", code=2)
        before = self.receipts()
        result = self.call("rollback")
        self.assertIsNone(result["next_phase"])
        self.assertEqual(self.receipts(), before)

    def test_private_modes_and_reserved_names(self):
        self.call("inspect")
        self.call("snapshot")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        for path in self.root.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        (self.root / "state.json").chmod(0o644)
        self.call("drain", code=2)
        (self.root / "state.json").chmod(0o600)
        self.root.chmod(0o755)
        self.call("drain", code=2)

    def test_refuses_preexisting_directory_and_reuse(self):
        self.root.mkdir(mode=0o700)
        self.call("inspect", code=2)
        self.call("rehearse", code=2)
        self.call("snapshot", code=2)
        self.assertFalse(list(self.root.iterdir()))
        self.root.rmdir()
        self.call("inspect")
        self.call("inspect", code=2)
        self.call("rehearse", code=2)

    def test_refuses_unexpected_scratch_entry(self):
        self.call("inspect")
        foreign = self.root / "foreign"
        foreign.write_text("keep me")
        self.assertIn("unexpected entry", self.call("snapshot", code=2)["reason"])
        self.assertEqual(foreign.read_text(), "keep me")

    def test_refuses_pending_file_impossible_for_current_checkpoint(self):
        self.call("inspect")
        pending = self.root / "state.json.pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"keep me")
        self.assertIn(
            "unexpected pending file", self.call("snapshot", code=2)["reason"]
        )
        self.assertEqual(pending.read_bytes(), b"keep me")

    def test_refuses_parent_replacement_after_locking_root(self):
        parent = self.parent / "private"
        parent.mkdir(mode=0o700)
        path = parent / "example-run"
        with COMPANION.scratch(str(path), create=True) as root:
            original = self.parent / "original"
            parent.rename(original)
            parent.mkdir(mode=0o700)
            path.mkdir(mode=0o700)
            with self.assertRaisesRegex(COMPANION.Refusal, "parent identity"):
                with root.attempt("example-attempt"):
                    self.fail("created a child following a replaced parent")
            self.assertFalse(list(path.iterdir()))
            self.assertFalse(list((original / path.name).iterdir()))

    def test_refuses_root_and_ancestor_symlinks(self):
        outer = self.parent / "actual"
        outer.mkdir(mode=0o700)
        alias = self.parent / "alias"
        alias.symlink_to(outer, target_is_directory=True)
        self.call("inspect", root=alias / "example-run", code=2)
        self.root.symlink_to(outer, target_is_directory=True)
        self.call("inspect", code=2)
        self.call("snapshot", code=2)
        self.assertFalse(list(outer.iterdir()))

    def test_refuses_ancestor_symlink_deeper_than_immediate_parent(self):
        outer = self.parent / "actual"
        container = outer / "private"
        outer.mkdir(mode=0o700)
        container.mkdir(mode=0o700)
        alias = self.parent / "alias"
        alias.symlink_to(outer, target_is_directory=True)
        self.call("inspect", root=alias / "private" / "example-run", code=2)
        self.assertFalse(list(container.iterdir()))

    def test_refuses_symlink_hardlink_and_fifo_data(self):
        self.call("inspect")
        data = self.root / "state.json"
        outside = self.parent / "outside"
        data.rename(outside)
        original = outside.read_bytes()
        for link in (
            lambda: data.symlink_to(outside),
            lambda: os.link(outside, data),
            lambda: os.mkfifo(data, 0o600),
        ):
            link()
            self.call("snapshot", code=2)
            self.assertEqual(outside.read_bytes(), original)
            data.unlink()

    def test_refuses_external_paths_and_unapproved_arguments(self):
        self.call("inspect", root="example-relative", code=2)
        self.call("inspect", root=str(self.parent) + "/../example-escape", code=2)
        self.call("inspect", root=self.parent / "foreign-name", code=2)
        self.call("inspect", "--state", str(self.parent / "outside"), code=2)
        self.call("inspect", "--fixture", str(self.parent / "outside"), code=2)
        self.call("inspect", "--target", "example-live", code=2)
        self.parent.chmod(0o755)
        self.call("inspect", code=2)
        self.assertFalse(list(self.parent.iterdir()))

    def test_refuses_moved_or_copied_scratch_root(self):
        self.call("inspect")
        alias = self.parent / "example-moved"
        copied = self.parent / "example-copied"
        copied.mkdir(mode=0o700)
        for path in self.root.iterdir():
            fd = os.open(
                copied / path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(fd, "wb") as stream:
                stream.write(path.read_bytes())
        self.assertIn(
            "foreign scratch root", self.call("snapshot", root=copied, code=2)["reason"]
        )
        self.root.rename(alias)
        self.assertIn(
            "foreign scratch root", self.call("snapshot", root=alias, code=2)["reason"]
        )

    def test_refuses_same_root_concurrent_owner(self):
        self.call("inspect")
        with COMPANION.scratch(str(self.root)):
            self.assertIn(
                "another process owns", self.call("snapshot", code=2)["reason"]
            )
        self.call("snapshot")

    def test_unpublished_root_cannot_be_locked_by_a_phase_reader(self):
        mkdir = os.mkdir

        def probe(path, mode, *, dir_fd):
            mkdir(path, mode, dir_fd=dir_fd)
            with mock.patch.object(
                COMPANION.fcntl,
                "flock",
                side_effect=AssertionError("preempted creator"),
            ):
                result = self.call("snapshot", code=2)
                self.assertIn("inspect did not complete", result["reason"])

        with mock.patch.object(os, "mkdir", probe):
            self.call("inspect")
        self.call("snapshot")


if __name__ == "__main__":
    unittest.main()
