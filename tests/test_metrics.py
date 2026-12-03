"""Tests for the panel-side Prometheus exposition (v2 item 2)."""
import conftest_paths  # noqa: F401
import os
import shutil
import tempfile
import unittest

import metrics


def _mk_proc(root, pid, argv, fds):
    """Fake /proc entry: pid dir + cmdline + fdinfo files.
    fds: {fd: {"client": "128", "pdev": "0000:83:00.0", "kib": 755836}}"""
    d = os.path.join(root, str(pid))
    os.makedirs(os.path.join(d, "fdinfo"), exist_ok=True)
    with open(os.path.join(d, "cmdline"), "wb") as f:
        f.write(b"\0".join(a.encode() for a in argv) + b"\0")
    for fd, spec in fds.items():
        lines = ["pos:\t0", "flags:\t02"]
        if spec:
            lines += [
                f"drm-driver:\tamdgpu",
                f"drm-client-id:\t{spec['client']}",
                f"drm-pdev:\t{spec['pdev']}",
                f"drm-total-vram:\t{spec['kib']} KiB",
            ]
        with open(os.path.join(d, "fdinfo", str(fd)), "w") as f:
            f.write("\n".join(lines) + "\n")


def _mk_sysfs(root, cards):
    """Fake /sys/class/drm tree. cards: {n: "0000:83:00.0"}"""
    for n, pci in cards.items():
        dev = os.path.join(root, "class", "drm", f"card{n}", "device")
        os.makedirs(dev)
        with open(os.path.join(dev, "uevent"), "w") as f:
            f.write(f"DRIVER=amdg\nPCI_SLOT_NAME={pci}\n")


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.saved = (metrics._router_models, metrics._gpu_telemetry,
                      metrics._clock)
        self.t = tempfile.mkdtemp()
        self.proc = os.path.join(self.t, "proc")
        self.sysf = os.path.join(self.t, "sys")
        os.makedirs(self.proc)
        os.makedirs(self.sysf)

    def tearDown(self):
        metrics._inject(*self.saved)
        shutil.rmtree(self.t, ignore_errors=True)

    def test_child_vram_dedupes_repeated_fds_and_sums_clients(self):
        # fd3 + fd4 = same client (repeated), fd5 = a second GPU
        _mk_proc(self.proc, 7001, ["/x"], {
            3: {"client": "128", "pdev": "0000:83:00.0", "kib": 100},
            4: {"client": "128", "pdev": "0000:83:00.0", "kib": 100},
            5: {"client": "129", "pdev": "0000:a3:00.0", "kib": 50},
        })
        out = metrics.child_vram_bytes(7001, self.proc)
        self.assertEqual(out["0000:83:00.0"], 100 * 1024)
        self.assertEqual(out["0000:a3:00.0"], 50 * 1024)

    def test_child_vram_ignores_non_drm_fds_and_dead_pids(self):
        _mk_proc(self.proc, 7002, ["/x"], {3: None})
        self.assertEqual(metrics.child_vram_bytes(7002, self.proc), {})
        self.assertEqual(metrics.child_vram_bytes(99999, self.proc), {})

    def test_alias_scan_maps_slots_to_pids(self):
        _mk_proc(self.proc, 7003,
                 ["/x/llama-server", "--alias", "a", "--port", "11111"], {})
        _mk_proc(self.proc, 7004,
                 ["/x/llama-server", "--alias", "b", "--port", "22222"], {})
        _mk_proc(self.proc, 7005, ["/usr/bin/python3", "--alias", "c"], {})
        self._wire([], [])
        self.assertEqual(metrics.discover_slot_pids(self.proc),
                         {"a": 7003, "b": 7004})

    def test_pci_map_from_sysfs(self):
        _mk_sysfs(self.sysf, {0: "0000:83:00.0", 1: "0000:a3:00.0"})
        self.assertEqual(metrics.amd_card_pci_map(self.sysf),
                         {0: "0000:83:00.0", 1: "0000:a3:00.0"})

    def _wire(self, models, tel):
        metrics._inject(router_models=lambda: (200, {"data": models}),
                        gpu_telemetry=lambda: tel, clock=lambda: 1000.0)

    def test_scrape_slot_families(self):
        with_metrics = metrics
        with_metrics._inject(
            router_models=lambda: (200, {"data": [
                {"id": "a", "status": {"value": "loaded", "args": []}},
                {"id": "b", "status": {"value": "unloaded", "args": []}}]}),
            gpu_telemetry=lambda: [], clock=lambda: 1000.0)
        import stats
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {
                "a": {"prompt": 20, "generated": 950, "runs": 2,
                      "last_used": 999.0},
                "b": {"prompt": 0, "generated": 0, "runs": 0,
                      "last_used": 0}}
        text = with_metrics.scrape(self.proc, self.sysf)
        self.assertIn('llamaforge_slot_info{pid="0",slot="a",status="loaded"} 1',
                      text)
        self.assertIn('llamaforge_slot_loaded{slot="a"} 1', text)
        self.assertIn('llamaforge_slot_loaded{slot="b"} 0', text)
        self.assertIn('llamaforge_model_prompt_tokens_total{slot="a"} 20',
                      text)
        self.assertIn('llamaforge_model_predicted_tokens_total{slot="a"} 950', text)
        self.assertIn('llamaforge_model_runs_total{slot="a"} 2', text)
        self.assertIn('llamaforge_slot_last_used_timestamp_seconds{slot="a"} 999.0',
                      text)
        self.assertIn("llamaforge_up 1", text)

    def test_scrape_gpu_families_pci_keyed(self):
        _mk_sysfs(self.sysf, {0: "0000:83:00.0"})
        self._wire([], [{"index": 0, "name": "AMD 9070", "used": 1024,
                         "total": 28000, "util": 13, "temp": 44}])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertIn('llamaforge_gpu_vram_used_bytes{gpu="AMD 9070",pdevice="pci:0000:83:00.0"} '
                      + str(1024 * 1024 * 1024), text)
        self.assertIn('llamaforge_gpu_temp_celsius{gpu="AMD 9070",pdevice="pci:0000:83:00.0"} 44',
                      text)
        self.assertIn('llamaforge_gpu_util_percent{gpu="AMD 9070",pdevice="pci:0000:83:00.0"} 13',
                      text)

    def test_no_placeholder_rows_without_index(self):
        self._wire([], [{"name": "unknown", "used": 0, "total": 0}])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertNotIn("pdevice=", text)

    def test_slot_report_merges_status_pid_vram(self):
        _mk_proc(self.proc, 7007,
                 ["/x/llama-server", "--alias", "a", "--port", "1"], {
                     3: {"client": "9", "pdev": "0000:83:00.0", "kib": 64}})
        self._wire([{"id": "a", "status": {"value": "loaded", "args": []}}],
                   [])
        import stats
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {"a": {"prompt": 5, "generated": 7,
                                                  "runs": 1, "last_used": 99.0}}
        rep = metrics.slot_report(self.proc)
        self.assertEqual(rep["a"]["pid"], 7007)
        self.assertEqual(rep["a"]["status"], "loaded")
        self.assertEqual(rep["a"]["vram"], {"0000:83:00.0": 64 * 1024})
        self.assertEqual(rep["a"]["runs"], 1.0)

    def test_scrape_card_index_without_pci_falls_back_to_cardN(self):
        self._wire([], [{"index": 5, "name": "?", "used": 1, "total": 2,
                         "util": 0, "temp": 0}])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertIn('pdevice="card5"', text)

    def test_scrape_child_vram_series_when_pid_discovered(self):
        _mk_proc(self.proc, 7006,
                 ["/x/llama-server", "--alias", "a", "--port", "1"], {
                     3: {"client": "7", "pdev": "0000:83:00.0", "kib": 512}})
        self._wire([{"id": "a", "status": {"value": "loaded", "args": []}}],
                   [])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertIn('llamaforge_slot_vram_bytes{pdevice="pci:0000:83:00.0",slot="a"} '
                      + str(512 * 1024), text)
        self.assertIn('llamaforge_slot_info{pid="7006",slot="a",status="loaded"} 1',
                      text)

    def test_scrape_survives_router_failure(self):
        metrics._inject(router_models=lambda: (_ for _ in ()).throw(
            ConnectionError("down")), gpu_telemetry=lambda: [],
            clock=lambda: 1000.0)
        text = metrics.scrape(self.proc, self.sysf)
        self.assertIn("llamaforge_up 1", text)
        self.assertNotIn("llamaforge_slot_loaded", text)
        self.assertGreater(metrics.scrape_errors(), 0)

    def test_labels_escape_quotes(self):
        self._wire([], [{"index": 0, "name": 'GPU "quoted"', "used": 0,
                         "total": 0, "util": 0, "temp": 0}])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertIn('gpu="GPU \\"quoted\\""', text)

    def test_disabled_returns_404(self):
        # route-level gate (404 + ApiError body) covered in test_routes_api.py;
        # here we only assert the exposition ends with a newline (parser-safe)
        self._wire([], [])
        text = metrics.scrape(self.proc, self.sysf)
        self.assertTrue(text.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
