"""server.py の単体テスト（標準ライブラリ unittest）。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import server


class VideoPromptSaverServerTest(unittest.TestCase):
    def _make_fake_runner(self, root: Path) -> Path:
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / "run_batch.py").write_text("# stub\n", encoding="utf-8")
        return root

    def test_save_batch_json_valid_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            batch = {
                "schema_version": "1.0",
                "batch_id": "test_batch_01",
                "model_name": "minimax_h3",
                "jobs": [{"job_id": "j1", "prompt": "hello"}],
            }
            batch_id, saved_path = server.save_batch_json(runner, batch)
            self.assertEqual(batch_id, "test_batch_01")
            self.assertTrue(saved_path.is_file())
            self.assertEqual(saved_path.parent, (runner / "tmp_script").resolve())

            with self.assertRaises(ValueError):
                server.save_batch_json(runner, {**batch, "batch_id": "../evil"})
            with self.assertRaises(ValueError):
                server.save_batch_json(runner, {**batch, "schema_version": "9.9"})
            with self.assertRaises(ValueError):
                server.save_batch_json(runner, {**batch, "jobs": []})

    def test_build_launch_ps1_quotes_and_rejects_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            batch_path = runner / "tmp_script" / "ok_01.json"
            batch_path.parent.mkdir(parents=True)
            batch_path.write_text("{}", encoding="utf-8")

            script = server.build_launch_ps1(runner, batch_path, vm_profiles="A100,G4,L4")
            self.assertIn("--vm-profiles $VmProfiles", script)
            self.assertIn("--storage-mode $StorageMode", script)
            self.assertIn("tmp_script/ok_01.json", script)

            hf_script = server.build_launch_ps1(
                runner,
                batch_path,
                vm_profiles="L4,A100",
                storage_mode="hf",
                retry_forever=True,
                vm_retry_interval_sec=180,
                output_dir=str(runner / "out"),
            )
            self.assertIn("'hf'", hf_script)
            self.assertIn("--retry-forever --vm-retry-interval-sec 180", hf_script)
            self.assertIn("--output-dir $OutputDir", hf_script)

            with self.assertRaises(ValueError):
                server.build_launch_ps1(runner, batch_path, vm_profiles="A100; Remove-Item x")
            with self.assertRaises(ValueError):
                server.build_launch_ps1(runner, batch_path, storage_mode="invalid")

    def test_list_execution_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            logs_dir = runner / "logs"
            logs_dir.mkdir()
            log_payload = {
                "execution_id": "exec-1",
                "batch_id": "b1",
                "status": "completed",
                "started_at": "2026-12-22T10:00:00+09:00",
                "ended_at": "2026-12-22T10:30:00+09:00",
                "cu_before": 730.0,
                "cu_after": 728.5,
                "jobs": [
                    {"job_id": "j1", "status": "succeeded", "elapsed_sec": 900.0},
                    {"job_id": "j2", "status": "failed", "elapsed_sec": 120.0, "error_code": "ERR-JOB"},
                ],
            }
            (logs_dir / "batch_b1_exec-1.json").write_text(json.dumps(log_payload), encoding="utf-8")
            (logs_dir / "batch_broken.json").write_text("{broken", encoding="utf-8")

            entries = server.list_execution_logs(runner, limit=5)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["cu_consumed"], 1.5)
            self.assertEqual(entries[0]["succeeded_count"], 1)
            self.assertEqual(entries[0]["failed_count"], 1)

    def test_load_default_runner_dir_from_local_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "local_config.json"
            cfg.write_text(json.dumps({"runner_dir": "C:\\dummy\\runner"}), encoding="utf-8")
            self.assertEqual(server.load_default_runner_dir(config_path=cfg), "C:\\dummy\\runner")

    def test_load_default_runner_dir_dynamic_relative_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_base = root / "code tmp" / "video_prompt_saver"
            fake_base.mkdir(parents=True)
            fake_runner = self._make_fake_runner(root / "python" / "colab-cli-comfyui-runner")
            missing_cfg = root / "no_local_config.json"
            found = server.load_default_runner_dir(config_path=missing_cfg, base_dir=fake_base)
            self.assertEqual(found, str(fake_runner.resolve()))

    def test_load_default_runner_dir_embedded_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_runner = self._make_fake_runner(Path(tmp) / "colab-cli-comfyui-runner")
            fake_base = fake_runner / "video_prompt_saver"
            fake_base.mkdir(parents=True)
            missing_cfg = fake_runner / "no_local_config.json"
            found = server.load_default_runner_dir(config_path=missing_cfg, base_dir=fake_base)
            self.assertEqual(found, str(fake_runner.resolve()))

    def test_get_live_status_running_and_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            (runner / "state").mkdir()
            (runner / "logs").mkdir()
            (runner / "state" / "active_batch.lock").write_text(
                json.dumps(
                    {
                        "batch_id": "b_live",
                        "session_name": "ccr-live",
                        "acquired_at": "2026-12-22T13:00:00+09:00",
                    }
                ),
                encoding="utf-8",
            )
            (runner / "logs" / "batch_b_live_1.json").write_text(
                json.dumps(
                    {
                        "execution_id": "1",
                        "batch_id": "b_live",
                        "status": "vm_provisioning",
                        "started_at": "2026-12-22T13:00:00+09:00",
                        "cu_before": 726.65,
                        "jobs": [{"job_id": "j1", "status": "pending"}],
                    }
                ),
                encoding="utf-8",
            )
            st = server.get_live_status(
                runner,
                active_command_getter=lambda: "colab new -s ccr-live --gpu G4",
                pid_alive_checker=lambda _pid: True,
            )
            self.assertEqual(st["state"], "running")
            self.assertTrue(st["is_running"])
            self.assertFalse(st["can_launch"])
            self.assertEqual(st["phase"], "vm_provisioning")
            self.assertEqual(st["active_command"], "colab new -s ccr-live --gpu G4")
            self.assertEqual(st["job_count"], 1)

    def test_get_live_status_detects_stale_lock_and_clears_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            (runner / "state").mkdir()
            (runner / "logs").mkdir()
            lock_path = runner / "state" / "active_batch.lock"
            lock_path.write_text(
                json.dumps(
                    {
                        "batch_id": "b_stale",
                        "pid": 99999,
                        "session_name": "ccr-stale",
                        "acquired_at": "2026-12-22T14:10:00+09:00",
                    }
                ),
                encoding="utf-8",
            )
            st = server.get_live_status(
                runner,
                active_command_getter=lambda: None,
                pid_alive_checker=lambda _pid: False,
            )
            self.assertEqual(st["state"], "stale_lock")
            self.assertFalse(st["is_running"])
            self.assertTrue(st["has_stale_lock"])
            self.assertFalse(st["can_launch"])
            self.assertEqual(st["lock_pid"], 99999)
            self.assertFalse(st["lock_pid_alive"])

            with self.assertRaises(RuntimeError):
                server.clear_stale_lock(
                    runner,
                    active_command_getter=lambda: None,
                    pid_alive_checker=lambda _pid: False,
                    sessions_checker=lambda: ["ccr-stale"],
                )
            self.assertTrue(lock_path.is_file())

            cleared = server.clear_stale_lock(
                runner,
                active_command_getter=lambda: None,
                pid_alive_checker=lambda _pid: False,
                sessions_checker=lambda: [],
            )
            self.assertTrue(cleared["cleared"])
            self.assertFalse(lock_path.is_file())

    def test_build_launch_popen_kwargs_preserves_win32_console_stdin(self) -> None:
        win_kwargs = server.build_launch_popen_kwargs(platform="win32")
        self.assertIn("creationflags", win_kwargs)
        self.assertNotIn("stdin", win_kwargs)
        self.assertNotIn("stdout", win_kwargs)
        self.assertNotIn("stderr", win_kwargs)

    def _make_batch(self, batch_id: str) -> dict[str, object]:
        return {
            "schema_version": "1.0",
            "batch_id": batch_id,
            "model_name": "minimax_h3",
            "jobs": [{"job_id": "j1", "prompt": "hello"}],
        }

    def test_queue_enqueue_while_busy_persist_and_reorder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = self._make_fake_runner(root / "runner")
            qpath = root / "queue.json"
            launched: list[str] = []

            def _fake_launcher(_r: Path, bp: Path, **_kw: object) -> Path:
                launched.append(bp.name)
                return bp.with_suffix(".launch.ps1")

            qm = server.QueueManager(
                queue_path=qpath,
                status_getter=lambda _r: {"is_running": True, "can_launch": False, "phase": "vm_provisioning"},
                logs_getter=lambda _r, limit=10: [],
                launcher=_fake_launcher,
            )
            item1 = qm.enqueue(runner, self._make_batch("b_01"))
            item2 = qm.enqueue(runner, self._make_batch("b_02"))
            item3 = qm.enqueue(runner, self._make_batch("b_03"), position="head")
            self.assertEqual(
                [i["batch_id"] for i in qm.get_snapshot(include_external=False)["items"]],
                ["b_03", "b_01", "b_02"],
            )

            # 接続待ち・実行中でも tick は起動せずキューを保持する
            snap = qm.tick()
            self.assertEqual(launched, [])
            self.assertEqual(snap["counts"]["queued"], 3)

            # 並び替え・キャンセル・再読み込み永続化
            qm.reorder(item2["id"], "up")
            self.assertEqual(
                [i["batch_id"] for i in qm.get_snapshot(include_external=False)["items"]],
                ["b_03", "b_02", "b_01"],
            )
            qm.cancel(item1["id"])
            self.assertEqual(qm.get_snapshot(include_external=False)["counts"]["cancelled"], 1)

            qm_reloaded = server.QueueManager(queue_path=qpath)
            self.assertEqual(
                [i["id"] for i in qm_reloaded.get_snapshot(include_external=False)["items"]],
                [item3["id"], item2["id"], item1["id"]],
            )

    def test_queue_dispatch_completion_and_on_failure_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = self._make_fake_runner(root / "runner")
            qpath = root / "queue.json"
            state = {"is_running": False, "can_launch": True, "phase": "idle", "state": "idle"}
            logs: list[dict[str, object]] = []
            launched: list[str] = []

            def _fake_launcher(_r: Path, bp: Path, **_kw: object) -> Path:
                launched.append(bp.stem)
                return bp.with_suffix(".launch.ps1")

            qm = server.QueueManager(
                queue_path=qpath,
                status_getter=lambda _r: dict(state),
                logs_getter=lambda _r, limit=10: list(logs),
                launcher=_fake_launcher,
            )
            qm.update_settings({"on_failure": "pause", "max_queue_items": 5, "default_vm_profiles": "L4,A100"})
            item1 = qm.enqueue(runner, self._make_batch("b_fail"))
            qm.enqueue(runner, self._make_batch("b_next"))

            # 先頭が起動し waiting_connection になる
            snap = qm.tick()
            self.assertEqual(launched, ["b_fail"])
            self.assertEqual(snap["items"][0]["status"], "waiting_connection")

            # ログが aborted で終了すると failed になり on_failure=pause で一時停止
            logs.append({"batch_id": "b_fail", "status": "aborted", "succeeded_count": 0, "job_count": 1})
            snap = qm.tick()
            self.assertEqual(snap["items"][0]["status"], "failed")
            self.assertTrue(snap["paused"])

            # 再投入して再開すると待機に戻り、b_next が起動可能になる
            qm.retry(item1["id"])
            qm.set_paused(False)
            logs.clear()
            snap = qm.tick()
            self.assertEqual(launched, ["b_fail", "b_next"])
            self.assertEqual(snap["items"][0]["status"], "waiting_connection")

    def test_queue_settings_validation_and_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = self._make_fake_runner(root / "runner")
            qm = server.QueueManager(queue_path=root / "queue.json")
            qm.update_settings({"max_queue_items": 1, "default_storage_mode": "hf"})
            qm.enqueue(runner, self._make_batch("b_one"))
            with self.assertRaises(ValueError):
                qm.enqueue(runner, self._make_batch("b_two"))
            with self.assertRaises(ValueError):
                qm.update_settings({"on_failure": "invalid"})
            with self.assertRaises(ValueError):
                qm.update_settings({"max_queue_items": 0})
            with self.assertRaises(ValueError):
                qm.update_settings({"default_vm_profiles": "A100; whoami"})

    def test_queue_snapshot_shows_external_running_batch_and_single_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = self._make_fake_runner(root / "runner")
            qm = server.QueueManager(
                queue_path=root / "queue.json",
                status_getter=lambda _r: {
                    "is_running": True,
                    "state": "running",
                    "phase": "vm_provisioning",
                    "batch_id": "ext_batch_01",
                    "job_count": 8,
                    "started_at": "2026-12-30T09:24:16+09:00",
                },
            )
            snap = qm.get_snapshot(runner_dir=runner)
            self.assertEqual(snap["counts"]["waiting_connection"], 1)
            self.assertEqual(snap["items"][0]["batch_id"], "ext_batch_01")
            self.assertTrue(snap["items"][0]["external"])
            self.assertEqual(snap["items"][0]["job_count"], 8)

            batch_path = runner / "tmp_script" / "ext_batch_01.json"
            batch_path.parent.mkdir(parents=True, exist_ok=True)
            batch_path.write_text("{}", encoding="utf-8")
            qm.record_external_launch(runner, "ext_batch_01", batch_path, self._make_batch("ext_batch_01"))
            snap_after = qm.get_snapshot(runner_dir=runner)
            self.assertEqual(snap_after["counts"]["waiting_connection"], 1)
            self.assertFalse(snap_after["items"][0].get("external", False))

    def test_get_live_status_reads_live_status_json_and_skips_cim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._make_fake_runner(Path(tmp))
            (runner / "state").mkdir()
            (runner / "logs").mkdir()
            (runner / "state" / "active_batch.lock").write_text(
                json.dumps({"batch_id": "b_fast", "pid": 12345, "session_name": "ccr-fast"}),
                encoding="utf-8",
            )
            (runner / "state" / "live_status.json").write_text(
                json.dumps(
                    {
                        "batch_id": "b_fast",
                        "phase": "vm_retry_wait",
                        "trying_gpu": "L4",
                        "round": 3,
                        "last_message": "L4 を確保中 (round 3)",
                    }
                ),
                encoding="utf-8",
            )
            cim_called = False

            def _should_not_run() -> str | None:
                nonlocal cim_called
                cim_called = True
                return "colab.exe"

            st = server.get_live_status(
                runner,
                active_command_getter=_should_not_run,
                pid_alive_checker=lambda _pid: True,
            )
            self.assertFalse(cim_called)
            self.assertEqual(st["trying_gpu"], "L4")
            self.assertEqual(st["round"], 3)
            self.assertEqual(st["last_message"], "L4 を確保中 (round 3)")

    def test_video_analysis_prompt_and_json_parser(self) -> None:
        p_i2v = server.build_video_analysis_prompt("minimax_h3_i2v", 6.5, 5)
        self.assertIn("integrated_multimodal_description", p_i2v)
        p_ref = server.build_video_analysis_prompt("minimax_h3_ref2va", 8.0, 6)
        self.assertIn("detailed_description", p_ref)
        p_ltx = server.build_video_analysis_prompt("ltx23", 5.0, 4)
        self.assertIn("positive", p_ltx)

        parsed = server._parse_json_from_llm_text('```json\n{"sections": {"positive": "dancer moving"}}\n```')
        self.assertEqual(parsed["sections"]["positive"], "dancer moving")
        fallback = server._parse_json_from_llm_text("plain text description")
        self.assertEqual(fallback["raw_prompt"], "plain text description")

        with self.assertRaises(ValueError):
            server._validate_local_ollama_url("https://example.com:11434")

    def test_analyze_video_file_returns_structured_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "sample.mp4"
            video.write_bytes(b"fake")

            def _fake_extractor(_vp: Path, out_dir: Path, **_kw: object) -> tuple[list[Path], float]:
                f1 = out_dir / "f1.jpg"
                f2 = out_dir / "f2.jpg"
                f1.write_bytes(b"jpg1")
                f2.write_bytes(b"jpg2")
                return [f1, f2], 5.2

            def _fake_vision(_frames: list[Path], _prompt: str, **_kw: object) -> str:
                return json.dumps(
                    {
                        "sections": {
                            "alignment": "For the target video, at 0.00 seconds, <Picture 1> is fully referenced.",
                            "integrated_multimodal_description": "[Shot 1] (00:00.000-00:05.200) Smooth dance motion.",
                            "overall_soundscape": "Soft ambient music.",
                            "non_diegetic_music": "N/A",
                        }
                    }
                )

            result = server.analyze_video_file(
                video,
                model_type="minimax_h3_i2v",
                ollama_model="qwen3.5:4b",
                num_frames=2,
                extractor=_fake_extractor,
                vision_caller=_fake_vision,
            )
            self.assertEqual(result["frame_count"], 2)
            self.assertEqual(result["duration_sec"], 5.2)
            self.assertIn("integrated_multimodal_description", result["sections"])
            self.assertEqual(result["raw_prompt"], "")


if __name__ == "__main__":
    unittest.main()
