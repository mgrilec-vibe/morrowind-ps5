import json
import runpy

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tools' / 'summarize-cpu-samples.py'


class CpuSampleSummarizerTests(unittest.TestCase):

    def test_function_ranges_keep_aliases_ambiguous_and_boundaries_half_open(self):
        functions = [
            (100, 110, 'alias'),
            (100, 110, 'alias'),
            (105, 115, 'overlap'),
            (120, 125, 'after_gap'),
        ]
        starts, ends, locations = self.summarizer['_build_function_ranges'](functions)
        find_location = self.summarizer['_find_interval_location']

        self.assertEqual(find_location(99, starts, ends, locations), (False, None))
        self.assertEqual(find_location(100, starts, ends, locations), (True, None))
        self.assertEqual(find_location(109, starts, ends, locations), (True, None))
        self.assertEqual(find_location(110, starts, ends, locations), (True, 2))
        self.assertEqual(find_location(114, starts, ends, locations), (True, 2))
        self.assertEqual(find_location(115, starts, ends, locations), (False, None))
        self.assertEqual(find_location(119, starts, ends, locations), (False, None))
        self.assertEqual(find_location(120, starts, ends, locations), (True, 3))
        self.assertEqual(find_location(124, starts, ends, locations), (True, 3))

    @classmethod
    def setUpClass(cls):
        cls.summarizer = runpy.run_path(str(SCRIPT))
        compiler = shutil.which('cc')
        nm = shutil.which('llvm-nm') or shutil.which('nm')
        if not compiler or not nm:
            raise unittest.SkipTest('a C compiler and llvm-nm or nm are required')
        cls.temporary = tempfile.TemporaryDirectory(prefix='cpu-sample-elf-')
        cls.root = Path(cls.temporary.name)
        source = cls.root / 'fixture.c'
        cls.elf = cls.root / 'fixture.elf'
        source.write_text(r'''__asm__(
".text\n"
".globl anchor\n"
".type anchor,@function\n"
"anchor:\n"
"  nop\n"
"  ret\n"
".size anchor,.-anchor\n"
".space 16\n"
".globl probe\n"
".type probe,@function\n"
"probe:\n"
"  nop\n"
"  ret\n"
".size probe,.-probe\n"
);
int main(void) { return 0; }
''', encoding='utf-8')
        subprocess.run([compiler, '-O0', '-fno-pie', '-no-pie', str(source), '-o', str(cls.elf)],
                       check=True, capture_output=True, text=True)
        result = subprocess.run([nm, '-n', '-S', '--defined-only', '-C', str(cls.elf)],
                                check=True, capture_output=True, text=True)
        cls.symbols = {}
        for line in result.stdout.splitlines():
            fields = line.split(None, 3)
            if len(fields) == 4 and fields[3] in ('anchor', 'probe'):
                cls.symbols[fields[3]] = (int(fields[0], 16), int(fields[1], 16))
        if set(cls.symbols) != {'anchor', 'probe'}:
            cls.temporary.cleanup()
            raise unittest.SkipTest('compiler did not emit fixture functions as sized symbols')

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, 'temporary'):
            cls.temporary.cleanup()

    def write_samples(self, path, pcs, *, sample_count=None, dropped_count=0, frame_ids=None):
        anchor, _ = self.symbols['anchor']
        data = {
            'version': 1,
            'method': 'SIGPROF/ITIMER_PROF',
            'requested_interval_us': 1000,
            'anchor_symbol': 'anchor',
            'anchor_address': f'0x{anchor + 0x100000:x}',
            'sample_count': len(pcs) + dropped_count if sample_count is None else sample_count,
            'recorded_count': len(pcs),
            'dropped_count': dropped_count,
            'invalid_context_count': 1,
            'pc_records': [f'0x{pc + 0x100000:x}' for pc in pcs],
        }
        if frame_ids is not None:
            data['frame_ids'] = frame_ids
        path.write_text(json.dumps(data), encoding='utf-8')

    def run_cli(self, samples, *extra):
        return subprocess.run([sys.executable, str(SCRIPT), '--samples', str(samples),
                               '--elf', str(self.elf), *extra],
                              check=False, capture_output=True, text=True)

    def test_cli_classifies_function_edges_and_retains_gap_and_outside_counts(self):
        anchor, anchor_size = self.symbols['anchor']
        probe, _ = self.symbols['probe']
        gap_pc = anchor + anchor_size + 4
        pcs = [anchor, anchor + anchor_size - 1, probe, gap_pc, 0]
        samples = self.root / 'samples.json'
        output = self.root / 'summary.json'
        self.write_samples(samples, pcs, dropped_count=2)

        completed = self.run_cli(samples, '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(result['runtime_relocation'], 0x100000)
        self.assertEqual(result['total_sample_count'], 7)
        self.assertEqual(result['total_recorded_count'], 5)
        self.assertEqual(result['total_dropped_count'], 2)
        self.assertEqual(result['total_invalid_context_count'], 1)
        self.assertEqual(result['selected_sample_count'], 5)
        self.assertIsNone(result['frame_id_filter'])
        self.assertEqual(result['count_scope'], 'selected_sample_count')
        self.assertEqual(result['classified_count'], 3)
        self.assertEqual(result['unknown_count'], 1)
        self.assertEqual(result['outside_image_count'], 1)
        self.assertEqual(result['functions'], [
            {'function': 'anchor', 'sample_count': 2,
             'percentage_of_selected_samples': 40.0},
            {'function': 'probe', 'sample_count': 1,
             'percentage_of_selected_samples': 20.0},
        ])

        self.assertEqual(len(result['elf_sha256']), 64)
        self.assertIn('not wall-clock FPS', result['measurement_note'])
        self.assertIn('not CPU time', result['measurement_note'])
        self.assertNotEqual(self.run_cli(samples, '--output', str(output)).returncode, 0)

    def test_cli_frame_filter_preserves_alignment_and_selected_denominator(self):
        anchor, anchor_size = self.symbols['anchor']
        probe, _ = self.symbols['probe']
        gap = anchor + anchor_size + 4
        samples = self.root / 'frame-filter.json'
        output = self.root / 'frame-filter-summary.json'
        self.write_samples(
            samples, [anchor, probe, anchor, gap, 0],
            frame_ids=[8, 7, 8, 7, 0],
        )
        data = json.loads(samples.read_text(encoding='utf-8'))
        data.update({
            'stack_bounds_available': True,
            'caller_records': [[], ['0x700123'], [], [], []],
            'sampling_stack_matches': [False, True, False, False, False],
        })
        samples.write_text(json.dumps(data), encoding='utf-8')

        completed = self.run_cli(samples, '--frame-id', '7', '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(result['frame_id_filter'], 7)
        self.assertEqual(result['selected_sample_count'], 2)
        self.assertEqual(result['total_recorded_count'], 5)
        self.assertEqual(result['count_scope'], 'selected_sample_count')
        self.assertEqual(result['classified_count'], 1)
        self.assertEqual(result['unknown_count'], 1)
        self.assertEqual(result['outside_image_count'], 0)
        self.assertEqual(result['functions'], [{
            'function': 'probe', 'sample_count': 1,
            'percentage_of_selected_samples': 50.0,
        }])
        self.assertEqual(result['caller_record_count'], 1)
        self.assertEqual(result['sampling_stack_match_count'], 1)

    def test_frame_id_array_validation_and_old_artifact_filter_error(self):
        samples = self.root / 'frame-validation.json'
        anchor, _ = self.symbols['anchor']
        self.write_samples(samples, [anchor, anchor], frame_ids=[0, 0xffffffff])
        self.assertEqual(self.run_cli(samples).returncode, 0)

        data = json.loads(samples.read_text(encoding='utf-8'))
        for frame_ids in ([True, 1], [-1, 1], [0, 0x100000000], [1]):
            data['frame_ids'] = frame_ids
            samples.write_text(json.dumps(data), encoding='utf-8')
            rejected = self.run_cli(samples)
            self.assertEqual(rejected.returncode, 2, frame_ids)
            self.assertIn('frame_ids', rejected.stderr)

        self.write_samples(samples, [anchor])
        missing = self.run_cli(samples, '--frame-id', '1')
        self.assertEqual(missing.returncode, 2)
        self.assertIn('no frame_ids attribution', missing.stderr)
        self.assertNotEqual(self.run_cli(samples, '--frame-id', '-1').returncode, 0)
        self.assertNotEqual(self.run_cli(samples, '--frame-id', '4294967296').returncode, 0)

    def test_cli_rejects_unbounded_or_untrusted_caller_chains(self):
        samples = self.root / 'caller-samples.json'
        self.write_samples(samples, [self.symbols['anchor'][0]])
        data = json.loads(samples.read_text(encoding='utf-8'))
        data.update({
            'stack_bounds_available': True,
            'caller_records': [['0x700123'] * 9],
            'sampling_stack_matches': [True],
        })
        samples.write_text(json.dumps(data), encoding='utf-8')
        malformed = self.run_cli(samples)
        self.assertEqual(malformed.returncode, 2)
        self.assertIn('at most 8 addresses', malformed.stderr)

        data['caller_records'] = [['0x700123']]
        data['sampling_stack_matches'] = [False]
        samples.write_text(json.dumps(data), encoding='utf-8')
        untrusted = self.run_cli(samples)
        self.assertEqual(untrusted.returncode, 2)
        self.assertIn('must be empty when the sampling stack does not match', untrusted.stderr)

    def test_cli_reports_executable_module_offsets_and_keeps_imports_as_metadata(self):
        module_start = 0x700000
        samples = self.root / 'external-module.json'
        output = self.root / 'external-module-summary.json'
        self.write_samples(samples, [module_start - 0x100000, module_start + 7 - 0x100000,
                                     module_start + 8 - 0x100000, 0x710000 - 0x100000])
        data = json.loads(samples.read_text(encoding='utf-8'))
        data.update({
            'modules': [{
                'name': 'libkernel_sys.sprx',
                'id': 17,
                'segments': [
                    {'address': f'0x{module_start:x}', 'size': 8, 'protection': 5},
                    {'address': '0x710000', 'size': 16, 'protection': 1},
                ],
            }],
            'module_query_errors': 2,
            'module_query_limit_reached': True,
            'known_imports': [{'name': 'clock_gettime', 'address': '0x700001'}],
        })
        samples.write_text(json.dumps(data), encoding='utf-8')

        completed = self.run_cli(samples, '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(result['outside_image_count'], 4)
        self.assertEqual(result['unknown_count'], 0)
        self.assertEqual(result['unmapped_pc_count'], 2)
        self.assertEqual(result['module_query_errors'], 2)
        self.assertTrue(result['module_query_limit_reached'])
        self.assertEqual(result['known_imports'], [
            {'name': 'clock_gettime', 'address': '0x700001'}])
        self.assertEqual(result['reported_module_locations'], [{
            'name': 'libkernel_sys.sprx',
            'id': 17,
            'segment_address': '0x700000',
            'segment_size': 8,
            'protection': 5,
            'sample_count': 2,
            'top_offsets': [{'offset': '0x0', 'sample_count': 1},
                            {'offset': '0x7', 'sample_count': 1}],
        }])
        self.assertEqual(result['functions'], [])

    def test_cli_bounds_reported_external_offsets(self):
        module_start = 0x700000
        samples = self.root / 'many-module-offsets.json'
        output = self.root / 'many-module-offsets-summary.json'
        self.write_samples(samples, [module_start + offset - 0x100000 for offset in range(33)])
        data = json.loads(samples.read_text(encoding='utf-8'))
        data['modules'] = [{
            'name': 'external.sprx',
            'id': 1,
            'segments': [{'address': f'0x{module_start:x}', 'size': 64, 'protection': 5}],
        }]
        samples.write_text(json.dumps(data), encoding='utf-8')

        completed = self.run_cli(samples, '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        location = result['reported_module_locations'][0]
        self.assertEqual(location['sample_count'], 33)
        self.assertEqual(len(location['top_offsets']), 32)
        self.assertEqual(location['top_offsets'][-1]['offset'], '0x1f')

    def test_cli_rejects_malformed_and_overflowing_module_segments(self):
        for segment, message in (
                ({'address': '0x10000000000000000', 'size': 1, 'protection': 5}, 'address'),
                ({'address': '0x0000800000000000', 'size': 1, 'protection': 5}, 'canonical'),
                ({'address': '0xffffffffffffffff', 'size': 2, 'protection': 5}, 'overflow'),
                ({'address': '0x700000', 'size': True, 'protection': 5}, 'size')):
            with self.subTest(segment=segment):
                samples = self.root / 'malformed-module.json'
                self.write_samples(samples, [])
                data = json.loads(samples.read_text(encoding='utf-8'))
                data['modules'] = [{'name': 'external', 'id': 1, 'segments': [segment]}]
                samples.write_text(json.dumps(data), encoding='utf-8')
                completed = self.run_cli(samples)
                self.assertEqual(completed.returncode, 2)
                self.assertIn(message, completed.stderr)

    def test_cli_leaves_overlapping_module_ranges_unmapped(self):
        samples = self.root / 'overlapping-modules.json'
        output = self.root / 'overlapping-summary.json'
        self.write_samples(samples, [0x700004 - 0x100000])
        data = json.loads(samples.read_text(encoding='utf-8'))
        data['modules'] = [
            {'name': 'first.sprx', 'id': 1,
             'segments': [{'address': '0x700000', 'size': 16, 'protection': 5}]},
            {'name': 'second.sprx', 'id': 2,
             'segments': [{'address': '0x700004', 'size': 16, 'protection': 5}]},
        ]
        samples.write_text(json.dumps(data), encoding='utf-8')

        completed = self.run_cli(samples, '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(result['outside_image_count'], 1)
        self.assertEqual(result['unmapped_pc_count'], 1)
        self.assertEqual(result['ambiguous_module_pc_count'], 1)
        self.assertEqual(result['reported_module_locations'], [])

    def test_cli_accepts_samples_without_optional_module_metadata(self):
        samples = self.root / 'legacy-samples.json'
        output = self.root / 'legacy-summary.json'
        self.write_samples(samples, [0])

        completed = self.run_cli(samples, '--output', str(output))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(result['outside_image_count'], 1)
        self.assertEqual(result['unmapped_pc_count'], 1)
        self.assertEqual(result['reported_module_locations'], [])

    def test_cli_rejects_inconsistent_sample_counts(self):
        samples = self.root / 'malformed.json'
        self.write_samples(samples, [self.symbols['anchor'][0]], sample_count=9)

        completed = self.run_cli(samples)

        self.assertEqual(completed.returncode, 2)
        self.assertIn('recorded_count + dropped_count', completed.stderr)
        self.assertEqual(completed.stdout, '')


if __name__ == '__main__':
    unittest.main()
