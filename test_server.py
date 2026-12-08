import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch
import server


class TelemetryTests(unittest.TestCase):
    def pod(self, gpus=1):
        return {
            'metadata': {'name': 'test-pod'},
            'spec': {'containers': [{'name': 'train', 'resources': {'limits': {'nvidia.com/gpu': gpus}}}]},
        }

    def test_only_assigned_gpu_uuid(self):
        out = (
            'GPU-mine\n'
            '0, GPU-other, NVIDIA H200, 99, 50, 1000, 143771, 40, 200, 700\n'
            '1, GPU-mine, NVIDIA H200, 42, 30, 81920, 143771, 52, 410, 700\n'
        )
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(1), 'test')
        self.assertFalse(errors)
        self.assertEqual([c['uuid'] for c in cards], ['GPU-mine'])
        self.assertEqual(cards[0]['util'], 42.0)
        self.assertEqual(cards[0]['power_limit'], 700.0)

    def test_assigned_gpu_by_index(self):
        out = (
            '0,1\n'
            '0, GPU-aaa, NVIDIA H200, 88, 60, 100000, 143771, 58, 500, 700\n'
            '1, GPU-bbb, NVIDIA H200, 91, 62, 102000, 143771, 60, 520, 700\n'
        )
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(2), 'test')
        self.assertFalse(errors)
        self.assertEqual([c['uuid'] for c in cards], ['GPU-aaa', 'GPU-bbb'])

    def test_exact_isolated_device_count_allowed(self):
        out = 'all\n0, GPU-only, NVIDIA H200, 75, 40, 50000, 143771, 45, 320, 700\n'
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(1), 'test')
        self.assertFalse(errors)
        self.assertEqual([c['uuid'] for c in cards], ['GPU-only'])

    def test_unverified_extra_gpus_rejected(self):
        out = (
            'all\n'
            '0, GPU-a, NVIDIA H200, 99, 50, 1000, 143771, 40, 200, 700\n'
            '1, GPU-b, NVIDIA H200, 88, 50, 1000, 143771, 40, 200, 700\n'
        )
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(1), 'test')
        self.assertEqual(cards, [])
        self.assertTrue(errors)

    def test_missing_utilization_is_none(self):
        out = 'GPU-mine\n0, GPU-mine, NVIDIA H200, [N/A], [N/A], 10, 100, 30, 90, 700\n'
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(1), 'test')
        self.assertFalse(errors)
        self.assertIsNone(cards[0]['util'])

    def test_out_of_range_nvml_glitch_ignored(self):
        out = 'GPU-mine\n0, GPU-mine, NVIDIA H20Z, 7407936, 999999, 1000, 143771, 999, 90, 700\n'
        with patch('server.run', return_value=out):
            cards, errors = server.telemetry(self.pod(1), 'test')
        self.assertFalse(errors)
        self.assertIsNone(cards[0]['util'])
        self.assertIsNone(cards[0]['mem_util'])
        self.assertIsNone(cards[0]['temp'])
        self.assertEqual(cards[0]['power'], 90.0)

    def test_quantities(self):
        self.assertEqual(server.quantity('500m'), 0.5)
        self.assertEqual(server.quantity('512Gi', True), 512.0)

    def test_stop_job_validation_and_command(self):
        with self.assertRaises(ValueError):
            server.stop_job('user-demo', 'coder-workspace-abc')
        with self.assertRaises(ValueError):
            server.stop_job('user-demo', 'bad;rm -rf /')
        with patch('server.run', return_value='job.batch "slurm-abc" deleted') as mock_run:
            out = server.stop_job('user-demo', 'slurm-abc')
        self.assertIn('deleted', out)
        mock_run.assert_called_once_with(
            ['kubectl', 'delete', 'job', 'slurm-abc', '-n', 'user-demo', '--request-timeout=15s'],
            timeout=20,
        )

    def test_adaptive_poll_mode_and_wakeup(self):
        orig_seen = server.last_client_seen
        orig_trigger = server.last_manual_trigger
        orig_state = dict(server.state)
        try:
            server.last_client_seen = 0.0
            server.last_manual_trigger = 0.0
            server.refresh_event.clear()
            server.state = {**server.state, 'updated': 1000.0}

            # No viewer yet -> idle mode (60s)
            self.assertEqual(server.current_poll_mode(now=1100.0), ('idle', 60))

            # Viewer arrives when data is older than active_interval -> wakes collector & switches to active (15s)
            woke = server.mark_client_seen(now=1100.0)
            self.assertTrue(woke)
            self.assertTrue(server.refresh_event.is_set())
            self.assertEqual(server.current_poll_mode(now=1150.0), ('active', 15))

            # Viewer stays absent past idle_after (120s) -> returns to idle (60s)
            self.assertEqual(server.current_poll_mode(now=1225.0), ('idle', 60))
        finally:
            server.last_client_seen = orig_seen
            server.last_manual_trigger = orig_trigger
            server.state = orig_state
            server.refresh_event.clear()

    def test_idle_tracking_and_recovery(self):
        server.card_idle_since.clear()
        rows = [{'name': 'p1', 'phase': 'Running', 'gpu': 1, 'cards': [{'uuid': 'GPU-1', 'util': 2.0}]}]
        server.update_idle_tracking(rows, now=1000.0)
        self.assertEqual(rows[0]['cards'][0]['idle_sec'], 0)
        self.assertEqual(rows[0]['max_idle_sec'], 0)
        self.assertEqual(rows[0]['idle_cards'], 1)

        server.update_idle_tracking(rows, now=1720.0)
        self.assertEqual(rows[0]['cards'][0]['idle_sec'], 720)
        self.assertEqual(rows[0]['max_idle_sec'], 720)

        rows[0]['cards'][0]['util'] = 85.0
        server.update_idle_tracking(rows, now=1740.0)
        self.assertEqual(rows[0]['cards'][0]['idle_sec'], 0)
        self.assertEqual(rows[0]['max_idle_sec'], 0)
        self.assertEqual(rows[0]['idle_cards'], 0)

    def test_history_db_persistence_and_gpu_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = server.HistoryDB(pathlib.Path(tmp) / 'history.db')
            now = time.time()
            pt1 = {
                't': now - 60, 'avg_util': 80.0, 'mem_pct': 70.0, 'mem_used_gb': 100.0,
                'mem_total_gb': 140.0, 'power_pct': 75.0, 'avg_power_w': 500.0,
                'idle_cards': 0, 'gpus': 8, 'sampled': 8,
            }
            pt2 = {**pt1, 't': now, 'avg_util': 60.0}
            db.record(pt1, [('proj-a', 8, 80.0, 0)], dt_sec=1800.0)  # 4 GPU-hours
            db.record(pt2, [('proj-b', 8, 60.0, 2)], dt_sec=900.0)  # 2 GPU-hours

            tl = db.load_timeline(now)
            self.assertEqual(len(tl), 2)
            summary = db.usage_summary(now)
            self.assertEqual(summary['today']['gpu_hours'], 6.0)
            self.assertEqual(len(summary['today']['by_project']), 2)
            self.assertEqual(summary['today']['by_project'][0]['project'], 'proj-a')
            self.assertEqual(summary['today']['by_project'][0]['gpu_hours'], 4.0)

    def test_resolve_job_project_data_and_home_paths(self):
        server._SCRIPT_PROJECT_CACHE.clear()
        self.assertEqual(
            server.resolve_job_project('/data/cz/c02_dense_event_tag/rsi_s4_pool_2000/submit.sh'),
            ('c02_dense_event_tag', 'rsi_s4_pool_2000/submit.sh'),
        )
        self.assertEqual(
            server.resolve_job_project('/home/jovyan/loop-video/experiments/job.sbatch'),
            ('loop-video', 'experiments/job.sbatch'),
        )

    def test_parse_script_metadata_and_parse_job(self):
        cm_data = {
            'entrypoint.sh': 'export SBATCH_JOB_NAME=eval-va-s4-bench\n',
            'script': (
                '#!/usr/bin/env bash\n'
                '#SBATCH --job-name=eval-va-s4-bench\n'
                '# AGY_SESSION: aeb99745-d2ca-40af-b476-49ce46d14010 | Audio-Visual World Model\n'
                '# AGY_TASK: Evaluate S4 checkpoint on diag12 & JavisBench64\n'
                'cd /data/cz/va-forcing\n'
                'python -u scripts/run_eval_va_s4_bench.py\n'
            ),
        }
        job_obj = {
            'metadata': {
                'name': 'slurm-profile-slurm-njz4b',
                'annotations': {'kjobctl.x-k8s.io/script': '/data/cz/va-forcing/scripts/job_va_s4_bench.sbatch'},
                'labels': {'kjobctl.x-k8s.io/mode': 'Slurm'},
            },
            'spec': {},
            'status': {'active': 1},
        }
        parsed = server.parse_job(job_obj, cm_data=cm_data)
        self.assertEqual(parsed['project'], 'va-forcing')
        self.assertEqual(parsed['sbatch_name'], 'eval-va-s4-bench')
        self.assertEqual(parsed['session_id'], 'aeb99745-d2ca-40af-b476-49ce46d14010')
        self.assertEqual(parsed['session_title'], 'Audio-Visual World Model')
        self.assertEqual(parsed['task_desc'], 'Evaluate S4 checkpoint on diag12 & JavisBench64')

    def test_parse_script_metadata_fallback_without_tags(self):
        cm_data = {
            'script': (
                '#!/bin/bash\n'
                '#SBATCH --job-name=c02-side-n2-27b4b\n'
                '#SBATCH --output=/data/cz/c02_dense_event_tag/side_exp_factorize/logs/node2_%j.out\n'
                'set -euo pipefail\n'
                '/data/cz/c03_visual_state_tracking/env/bin/c03-python /data/cz/c02_dense_event_tag/side_exp_factorize/run_node2_27b_4b.py\n'
            ),
        }
        meta = server.parse_script_metadata(cm_data)
        self.assertEqual(meta['sbatch_name'], 'c02-side-n2-27b4b')
        self.assertIsNone(meta['session_id'])
        self.assertIn('run_node2_27b_4b.py', meta['task_desc'])
        self.assertEqual(meta['fallback_project'], 'c02_dense_event_tag')

        # Even without #SBATCH --output, shared env/bin interpreter should not override target .py project
        cm_no_out = {
            'script': (
                '#!/bin/bash\n'
                '/data/cz/c03_visual_state_tracking/env/bin/c03-python /data/cz/c02_dense_event_tag/rsi_s4_pool_2000/run_orthogonal_3x4_matrix_8gpu.py\n'
            ),
        }
        self.assertEqual(server.parse_script_metadata(cm_no_out)['fallback_project'], 'c02_dense_event_tag')

    def test_summarize_pod_log_filters_noise(self):
        raw = (
            'Defaulted container "job-container" out of: job-container\n'
            '[transformers] `use_cache=True` is incompatible with gradient checkpointing.\n'
            '\x1b[32m[step 60/138] ep=2 loss=0.0711 elapsed=384.6s\x1b[0m\n'
        )
        self.assertEqual(server.summarize_pod_log(raw), '[step 60/138] ep=2 loss=0.0711 elapsed=384.6s')


if __name__ == '__main__':
    unittest.main()
