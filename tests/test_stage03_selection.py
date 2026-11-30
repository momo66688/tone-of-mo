import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from selection_cli import choose, copy_verified, face_summary, signature, union_ratio
from workflow import Run, RunLock


class SelectionTests(unittest.TestCase):
    def test_auto_uses_first_ten_in_original_order_but_explicit_overflow_fails(self):
        import contextlib
        from types import SimpleNamespace
        from unittest.mock import patch
        import selection_cli as module
        ids = [f"frame-{i}" for i in (7, 2, 10, 5, 11, 0, 1, 9, 3, 4, 6, 8)]
        records = [dict(id=ident, sources=[ident], relative=ident + ".CR3") for ident in ids]
        picks = {ident: "singleton" for ident in reversed(ids)}
        core = SimpleNamespace(VERSION="test", NORMAL=set(), RAW=set(), scan_files=lambda *a: records)
        with tempfile.TemporaryDirectory() as scratch, contextlib.ExitStack() as mocks:
            engine = Path(scratch)
            for name in (module.CORE, module.FACES):
                (engine / name).write_bytes(b"fixture")
            def stub(name, **kwargs):
                return mocks.enter_context(patch.object(module, name, **kwargs))
            stub("load_module", return_value=core)
            marks = stub("read_choices", return_value=(None, None))
            stub("signature", return_value=[1, 2, 3, 4])
            stub("prepare_burst")
            stub("choose", return_value=picks)
            stub("init_faces", return_value=(None, SimpleNamespace(FACE_VERSION="test"), "test"))
            stub("oriented_preview", side_effect=lambda *a: (contextlib.nullcontext(None), None))
            faces = stub("measure_faces", return_value=(0, 0))
            report = module.analyze(engine, engine, max_selected=10)
            self.assertEqual([row["photo_id"] for row in report["selected"]], ids[:10])
            diag = report["diagnostics"]
            self.assertEqual((diag["candidate_count"], diag["selected_count"], diag["max_selected"]),
                             (12, 10, 10))
            self.assertEqual(faces.call_count, 10)
            marks.return_value = ({ident: {"selected": True} for ident in ids}, "marks-digest")
            with self.assertRaisesRegex(ValueError, "max_selected=10"):
                module.analyze(engine, engine, max_selected=10)
            self.assertEqual(faces.call_count, 10)

    def test_limit_is_enforced_before_copying(self):
        import json
        from subprocess import CompletedProcess
        from unittest.mock import patch
        import selection_cli
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            origin = root / "inputs"
            engine = root / "engine"
            origin.mkdir()
            engine.mkdir()
            (engine / selection_cli.CORE).touch()
            run_id = str(uuid4())
            with RunLock(root / "lock", run_id) as lock:
                run = Run(root / "runs", lock, run_id)
                result = CompletedProcess([], 0, json.dumps({"selected": [{}] * 11}), "")
                with patch.object(selection_cli, "run_with_heartbeat", return_value=result), \
                        self.assertRaisesRegex(ValueError, "max_selected"):
                    selection_cli.select_manifest(run, origin, selector=engine, timeout=60,
                                                  max_selected=10, heartbeat=lambda: None)
                self.assertEqual(list(run.directory.iterdir()), [])

    def test_face_union_is_clipped_and_overlaps_count_once(self):
        self.assertAlmostEqual(union_ratio([(-5, 0, 10, 10), (2, 0, 5, 10)], 10, 10), .7)
        self.assertEqual(union_ratio([], 10, 10), 0)

    def test_unknown_ratio_excluded_known_zero_included(self):
        rows = [{"face_count": count, "face_area_ratio": ratio, "scene": scene}
                for count, ratio, scene in [(1, .3, "portrait"), (0, 0, "unknown"),
                                             (None, None, "unknown")]]
        scene, face = face_summary(rows)
        self.assertEqual(scene, {"total_selected": 3, "counts": {"unknown": 2, "portrait": 1}})
        self.assertEqual(face, {"with_face": 1, "with_unknown_ratio": 1, "mean_area_ratio": .15})
        self.assertIsNone(face_summary([])[1]["mean_area_ratio"])

    def test_explicit_empty_manual_marks_stay_empty(self):
        rows = [{"id": "a"}, {"id": "b"}]
        for marks in [{}, {"a": {"selected": False}}]:
            self.assertEqual(choose(None, rows, marks), {})
        self.assertEqual(choose(None, rows, {"b": {"selected": True}}), {"b": "operator_mark"})
        with self.assertRaises(ValueError):
            choose(None, rows, {"b": {"selected": "false"}})

    def test_burst_cover_and_singletons_use_native_decisions(self):
        class Engine:
            @staticmethod
            def burst_groups(rows):
                return [["a", "b"], ["c"]]

            @staticmethod
            def burst_cover(rows):
                return rows[1]

        self.assertEqual(choose(Engine(), [{"id": i} for i in "abc"], None),
                         {"b": "burst_cover", "c": "singleton"})

    def test_verified_copies_distinguish_duplicate_basenames_and_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin = root / "input"
            run_id = str(uuid4())
            with RunLock(root / "lock", run_id) as lock:
                run = Run(root / "runs", lock, run_id)
                for group in ["one", "two"]:
                    source = origin / group / "same.CR3"
                    source.parent.mkdir(parents=True)
                    data = group.encode()
                    source.write_bytes(data)
                    mtime = source.stat().st_mtime_ns
                    result, digest = copy_verified(run, origin, f"{group}/same.CR3",
                                                   signature(source))
                    self.assertEqual(result, f"selected/{group}/same.CR3")
                    self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                    self.assertEqual((run.directory / result).read_bytes(), data)
                    self.assertEqual(source.stat().st_mtime_ns, mtime)
                    with self.assertRaises(FileExistsError):
                        copy_verified(run, origin, f"{group}/same.CR3", signature(source))

    def test_changed_or_linked_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            file = root / "source.CR3"
            file.write_bytes(b"abc")
            run_id = str(uuid4())
            with RunLock(root / "lock", run_id) as lock:
                run = Run(root / "runs", lock, run_id)
                with self.assertRaises(ValueError):
                    copy_verified(run, root, "../source.CR3", [3, file.stat().st_mtime_ns])
                with self.assertRaises(ValueError):
                    copy_verified(run, root, "source.CR3", [4, file.stat().st_mtime_ns])
                os.link(file, root / "alias")
                with self.assertRaises((RuntimeError, ValueError)):
                    copy_verified(run, root, "source.CR3", [3, file.stat().st_mtime_ns])
