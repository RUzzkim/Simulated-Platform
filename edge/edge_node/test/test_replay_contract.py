"""离线回放产物与契约 schema 的一致性（不依赖原始轨迹数据）。"""
from __future__ import annotations

import csv
import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / 'test' / 'experiments'))

from jsonschema import Draft7Validator

import replay_trace_to_mqtt as replay

CONTRACT = BASE / 'docs' / 'contract'
RUN_ID = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
COLUMNS = ['t_s', 'event_type', 'event_joint', 'action', 'reason']
ROWS = [
    {'t_s': '0.50', 'event_type': '', 'event_joint': '', 'action': '', 'reason': ''},
    {'t_s': '1.20', 'event_type': 'JOINT_LOCKED', 'event_joint': '0', 'action': '', 'reason': ''},
    {'t_s': '1.45', 'event_type': '', 'event_joint': '', 'action': 'RECOVER', 'reason': 'TARGET_REACHED'},
]


class ReplayContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.trace = Path(cls.tmp.name) / f'{RUN_ID}.csv.gz'
        with gzip.open(cls.trace, 'wt', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(ROWS)
        cls.run_record = {
            'run_id': RUN_ID,
            'strategy': 'v2',
            'scenario': 'VALIDATION-LOCK-J0#s1T1',
            'seed': 300,
            'task_goal_rad': [0.0] * 6,
            'description': 'single joint lock recovery',
            'fault_joint': 0,
            'fault_onset_s': 1.2,
            'fault_detection_latency_ms': 20.0,
            'fault_injected': True,
            'recovered': True,
            'safe_stopped': False,
            'action': 'RECOVER',
            'decision_s': 1.45,
            'final_ee_error_m': 0.031,
            'recovery_time_s': 0.4,
            'stop_time_s': None,
            'peak_fault_joint_torque_nm': 12.5,
            'max_joint_speed_rad_s': 1.2,
            'max_joint_torque_nm': 12.5,
        }
        cls.summary = {'meta': {'source_sha256': {'algo.py': 'a' * 64}}}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def _validator(name):
        return Draft7Validator(json.loads((CONTRACT / name).read_text(encoding='utf-8')))

    def test_run_matches_contract(self):
        payload = replay.build_run(
            self.summary, self.run_record, str(self.trace), 1760000000000, 'SIM-001', 'ROBOT-001')
        self.assertEqual(payload['trace']['path'], f'{RUN_ID}.csv.gz')
        self.assertEqual(payload['task']['status'], 'RECOVERED')
        self.assertEqual([], list(self._validator('v2_run.schema.json').iter_errors(payload)))

    def test_events_match_contract(self):
        rows = replay.load_rows(str(self.trace))
        events = replay.build_events(rows, self.run_record, 1760000000000)
        self.assertEqual(['FAULT', 'DECISION'], [event['event_type'] for event in events])
        self.assertEqual(events[1]['action'], 'RECOVER')
        self.assertEqual(events[1]['reachability_status'], 'REACHABLE')
        validator = self._validator('v2_experiment_event.schema.json')
        for event in events:
            with self.subTest(event=event['event_type']):
                self.assertEqual([], list(validator.iter_errors(event)))

    def test_r2_manifest_and_geometrically_unreachable_traces_match_contract(self):
        repo_root = BASE.parents[1]
        manifest_path = (
            repo_root
            / 'docs'
            / 'experiments'
            / 'member-b-all-joints-noise-geometry-guard-r2'
            / 'manifest.json'
        )
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        runs_by_id = {item['run_id']: item for item in manifest['runs']}
        run_validator = self._validator('v2_run.schema.json')
        event_validator = self._validator('v2_experiment_event.schema.json')

        samples = manifest['replay_traces']
        self.assertEqual(6, len(samples))
        self.assertEqual(6, len({sample['run_id'] for sample in samples}))
        geo_stop_scenarios = {
            entry['scenario'] for entry in manifest['j0_locked_geometry']
            if entry['geometrically_proven_unreachable_at_score_tolerance']
        }
        fixed_geo_stop_samples = {
            'c27c0c9b2c8b4405844139e4572a1204': 'VALIDATION-LOCK-J0#s1T2#TQ12.5',
            '9afd3e72858a48bf8acb9635069be559': 'VALIDATION-LOCK-J0#s3T2#TQ12.5',
        }
        self.assertEqual(fixed_geo_stop_samples, {
            sample['run_id']: sample['scenario'] for sample in samples
            if sample['scenario'] in geo_stop_scenarios
        })

        for sample in samples:
            run_id = sample['run_id']
            with self.subTest(run_id=run_id):
                trace_path = repo_root / sample['trace_path']
                run_entry = runs_by_id[run_id]
                self.assertEqual(sample['scenario'], run_entry['scenario'])
                payload = replay.build_run(
                    manifest, run_entry, str(trace_path),
                    1760000000000, 'SIM-001', 'ROBOT-001',
                )
                self.assertEqual([], list(run_validator.iter_errors(payload)))
                self.assertEqual(run_id, payload['run_id'])
                self.assertEqual(sample['sha256'], payload['trace']['sha256'])
                self.assertEqual(manifest['source_sha256'], payload['source_sha256'])
                self.assertIn('[TQ12.5]', payload['scenario']['description'])
                rows = replay.load_rows(str(trace_path))
                events = replay.build_events(rows, run_entry, 1760000000000)
                self.assertEqual(['FAULT', 'DECISION'], [event['event_type'] for event in events])
                for event in events:
                    self.assertEqual([], list(event_validator.iter_errors(event)))
                    self.assertEqual(run_id, event['run_id'])
                if run_id in fixed_geo_stop_samples:
                    self.assertEqual(payload['decision']['action'], 'STOP')
                    self.assertEqual(payload['decision']['reason'], 'GEOMETRICALLY_UNREACHABLE')
                    self.assertEqual(payload['reachability']['status'], 'NO_FEASIBLE_PLAN')
                    self.assertEqual(payload['reachability']['reason'], 'GEOMETRICALLY_UNREACHABLE')
                    self.assertEqual(payload['task']['status'], 'SAFE_STOPPED')
                    decision_event = events[1]
                    self.assertEqual('STOP', decision_event['action'])
                    self.assertEqual('GEOMETRICALLY_UNREACHABLE', decision_event['reason'])
                    self.assertEqual('NO_FEASIBLE_PLAN', decision_event['reachability_status'])


if __name__ == '__main__':
    unittest.main()
