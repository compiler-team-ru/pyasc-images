import importlib.util
import json
import os
import subprocess
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from contextlib import ExitStack

from qualification import aggregate, asset_json, cell_status, interruption, partial_cases

spec = importlib.util.spec_from_file_location('resumable_pipeline', Path(__file__).with_name('pipeline.py'))
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)


def complete(nodes):
    return {'inventory': nodes, 'exitstatus': 0, 'events': [
        {'nodeid': n, 'phase': phase, 'outcome': 'passed', 'detail': '', 'xfail': None}
        for n in nodes for phase in ('setup', 'call', 'teardown')]}


class Progress(unittest.TestCase):
    def test_disk_guard_stops_only_this_shard_and_retains_evidence(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            folder = root / 'shards' / 'module'
            for name in ('cache', 'camodel', 'dumps'):
                (folder / name).mkdir(parents=True)
            (folder / 'evidence.json').write_text('{}')
            stack.enter_context(patch.object(pipeline, 'WORK', root))
            stack.enter_context(patch.object(pipeline, 'QUALIFY', True))
            stack.enter_context(patch.dict(os.environ, {'GITHUB_ACTIONS': 'false'}))
            stack.enter_context(patch.object(pipeline.shutil, 'disk_usage', side_effect=[
                SimpleNamespace(free=5 * 1024**3), SimpleNamespace(free=1024**3)]))
            process = stack.enter_context(patch.object(pipeline.subprocess, 'Popen')).return_value
            process.wait.side_effect = [subprocess.TimeoutExpired('docker', 10), 0]
            process.poll.return_value = None
            run = stack.enter_context(patch.object(pipeline.subprocess, 'run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')))
            rc = pipeline.container('image', folder, ['pytest'], source=True)
            state = json.loads((folder / 'container-state.json').read_text())
            self.assertEqual(interruption(rc, state['state'])[0], 'disk')
            self.assertNotEqual(rc, 0)
            self.assertFalse(state['timed_out'])
            process.kill.assert_called_once()
            self.assertEqual(run.call_args.args[0][:3], ['docker', 'rm', '-f'])
            self.assertEqual({p.name for p in folder.iterdir()},
                             {'evidence.json', 'output.log', 'container-state.json'})

    def test_shard_admission_timeout_and_nonzero_exit(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d, patch.object(pipeline.subprocess, 'run'), \
                patch.object(pipeline.subprocess, 'Popen') as start, \
                patch.object(pipeline.shutil, 'disk_usage') as usage:
            usage.return_value = SimpleNamespace(free=0)
            self.assertEqual(pipeline.run_shard([], None, Path(d), 100), (125, False, 0))
            start.assert_not_called()
            usage.return_value = SimpleNamespace(free=5 * 1024**3)
            start.return_value.wait.return_value = 1
            self.assertEqual(pipeline.run_shard([], None, Path(d), 100), (1, False, None))
            self.assertEqual(pipeline.run_shard([], None, Path(d), 0), (124, True, None))

    def test_case_cleanup_preserves_jit_and_evidence(self):
        import evidence
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ('camodel', 'cache', 'dumps'):
                (root / name).mkdir()
                (root / name / 'data').write_text('data')
            (root / 'camodel' / 'link').symlink_to(root / 'cache')
            (root / 'evidence.json').write_text('{}')
            with patch.dict(os.environ, {'DEV_EVIDENCE': str(root / 'evidence.json'), 'DEV_SHARD_SCRATCH':'1'}):
                evidence.pytest_runtest_logfinish('node', None)
            self.assertEqual(list((root / 'camodel').iterdir()), [])
            self.assertEqual(list((root / 'dumps').iterdir()), [])
            self.assertEqual((root / 'cache/data').read_text(), 'data')
            self.assertEqual((root / 'evidence.json').read_text(), '{}')

    def test_deadline_is_retryable_and_container_is_removed(self):
        for exitcode in (None, -9, 137, 0):
            with self.subTest(exitcode=exitcode), tempfile.TemporaryDirectory() as d:
                folder=Path(d)
                def run(args, **kwargs):
                    if args[:2] == ['docker', 'run']:
                        self.assertEqual(kwargs['timeout'], 1)
                        if exitcode is None:
                            raise subprocess.TimeoutExpired(args, 1)
                        return subprocess.CompletedProcess(args, exitcode)
                    return subprocess.CompletedProcess(args, 0, '{"Running":true,"OOMKilled":false}', '')
                with patch.object(pipeline.subprocess, 'run', side_effect=run) as execute:
                    rc=pipeline.container('image', folder, ['sleep', '600'], timeout=1)
                state=json.loads((folder/'container-state.json').read_text())
                self.assertEqual(state['timed_out'], exitcode is None)
                self.assertEqual(rc, 124 if exitcode is None else exitcode)
                if exitcode is None:
                    self.assertEqual(interruption(rc,state['state'],True),
                                     ('budget','Qualification batch budget exhausted',True))
                    self.assertEqual(interruption(rc,state['state'],False)[0], 'timeout')
                elif exitcode in (-9,137):
                    self.assertEqual(interruption(rc,state['state'],True)[0], 'interrupted')
                    self.assertFalse(interruption(rc,state['state'],True)[2])
                self.assertEqual(execute.call_args.args[0][:3], ['docker','rm','-f'])

    def test_kill_is_not_automatically_oom(self):
        self.assertEqual(interruption(137, {})[0], 'interrupted')
        self.assertFalse(interruption(137, {})[2])
        self.assertEqual(interruption(137, {'OOMKilled': True})[0], 'oom')
        self.assertFalse(interruption(137, {'OOMKilled': True})[2])
        self.assertTrue(interruption(124, {}, True)[2])
        self.assertFalse(interruption(124, {}, False)[2])

    def test_partial_cases_keep_failure_blocker_and_unstarted_distinct(self):
        e=complete(['done']);e['active_node']='killed'
        e['events'].append({'nodeid':'bad','phase':'call','outcome':'failed','detail':'assertion'})
        cases=partial_cases(e,['done','bad','killed','later'])
        self.assertEqual([c['status'] for c in cases],['passed','failed','blocked','not-run'])
        self.assertEqual(sum(c['completed'] for c in cases),1)

    def test_incomplete_aggregate_never_passes(self):
        modules=[{'status':'complete','collected':1,'executed':1,'counts':{'passed':1},'publishable':True},
                 {'status':'blocked','collected':1,'executed':0,'retryable':False}]
        s=aggregate(['a','b'],modules)
        self.assertEqual(s['executed'],1)
        self.assertEqual(cell_status(s),'blocked')
        self.assertFalse(s['publishable'])
        modules.append({'status':'not-run'})
        self.assertEqual(cell_status(aggregate(['a','b','c'],modules)),'incomplete')

    def test_legacy_partial_module_list_cannot_claim_full_completion(self):
        s=aggregate(['finished','missing'],[{'status':'complete','collected':1,'executed':1,
                                           'counts':{'passed':1},'publishable':True}])
        self.assertFalse(s['complete'])
        self.assertTrue(s['retryable'])
        self.assertFalse(s['publishable'])
        self.assertEqual(s['suite_status'],'incomplete')

    def test_asset_checksum_rejects_stale_download(self):
        import io
        r={'assets':[{'name':'state.json','id':123,'digest':'sha256:'+'0'*64,'browser_download_url':'https://example.com/state'}]}
        with patch('urllib.request.urlopen',return_value=io.BytesIO(b'{}')) as fetch:
            with self.assertRaisesRegex(AssertionError,'checksum'): asset_json(r,'state.json')
            self.assertIn('?asset=123',fetch.call_args.args[0])

    def test_atomic_plugin_survives_before_session_end(self):
        spec=importlib.util.spec_from_file_location('checkpoint_plugin',Path(__file__).with_name('evidence.py'))
        plugin=importlib.util.module_from_spec(spec);spec.loader.exec_module(plugin)
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'DEV_EVIDENCE':str(Path(d)/'evidence.json')}):
            plugin.inventory.extend(['a','b'])
            plugin.pytest_runtest_logstart('a',None)
            snapshot=json.loads((Path(d)/'evidence.json').read_text())
            self.assertEqual(snapshot['active_node'],'a')
            self.assertIsNone(snapshot['exitstatus'])
            self.assertEqual(snapshot['inventory'],['a','b'])

    def test_legacy_checkpoint_reuse_checks_exact_cell_and_inventory(self):
        import hashlib, tarfile, shutil
        from qualification import COMPATIBLE_RECIPES
        for wrong_cell in (False, True):
            with self.subTest(wrong_cell=wrong_cell), tempfile.TemporaryDirectory() as d, ExitStack() as stack:
                root=Path(d);work=root/'work';work.mkdir()
                cell={'id':'cell','qualification_recipe':'q'*64}
                module='x/test/unit/a.py';nodes=[module+'::test_a']
                source=root/'source';source.mkdir()
                pipeline.save(source/'identity.json',{'cell_id':'different' if wrong_cell else 'cell',
                                                      'module':module,'qualification_recipe':COMPATIBLE_RECIPES[0]})
                pipeline.save(source/'evidence.json',complete(nodes))
                (source/'junit.xml').write_text('<testsuites/>');(source/'output.log').write_text('passed')
                archive=root/'old.tar.gz'
                with tarfile.open(archive,'w:gz') as tar:
                    for f in source.iterdir():tar.add(f,arcname=f.name)
                asset={'name':pipeline.checkpoint_name(cell,module),'id':1,'browser_download_url':'https://example.com/checkpoint',
                       'digest':'sha256:'+hashlib.sha256(archive.read_bytes()).hexdigest()}
                stack.enter_context(patch.object(pipeline,'WORK',work))
                stack.enter_context(patch.object(pipeline,'collect',return_value=nodes))
                stack.enter_context(patch.object(pipeline,'ensure_release'))
                stack.enter_context(patch.object(pipeline,'release',side_effect=lambda tag: {'assets':[asset]} if tag.endswith(COMPATIBLE_RECIPES[0][:12]) else {'assets':[]}))
                stack.enter_context(patch.object(pipeline.base,'run'))
                stack.enter_context(patch.object(pipeline.base,'download',side_effect=lambda url,target,digest:shutil.copyfile(archive,target)))
                execute=stack.enter_context(patch.object(pipeline,'container'))
                stack.enter_context(patch.dict(os.environ,{'GITHUB_RUN_ID':'1','DEV_MAX_MODULES':'0','DEV_BUDGET_MINUTES':'240'}))
                if wrong_cell:
                    with self.assertRaises(AssertionError):pipeline.suite('image',cell,'unused')
                else:
                    result=pipeline.suite('image',cell,'unused')
                    self.assertTrue(result['complete']);self.assertEqual(result['executed'],1)
                    self.assertEqual(result['modules'][0]['evidence_recipe'],COMPATIBLE_RECIPES[0])
                execute.assert_not_called()

    def test_blocked_module_does_not_abort_other_modules(self):
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            work=Path(d);cell={'id':'cell','qualification_recipe':'q'*64}
            inventory=['x/test/unit/a.py::test_a','x/test/unit/b.py::test_b']
            stack.enter_context(patch.object(pipeline,'WORK',work))
            stack.enter_context(patch.object(pipeline,'RUN_STARTED',time.monotonic()))
            stack.enter_context(patch.object(pipeline,'collect',return_value=inventory))
            stack.enter_context(patch.object(pipeline,'ensure_release'))
            stack.enter_context(patch.object(pipeline,'release',side_effect=lambda tag: {'assets':[]} if tag.endswith('q'*12) else None))
            stack.enter_context(patch.object(pipeline.base,'run'))
            stack.enter_context(patch.dict(os.environ,{'GITHUB_RUN_ID':'1','DEV_MAX_MODULES':'0','DEV_BUDGET_MINUTES':'240'}))
            calls=[]
            def container(image,folder,command,**kwargs):
                node=inventory[len(calls)];calls.append(node)
                oom=len(calls)==1
                pipeline.save(folder/'container-state.json',{'returncode':137 if oom else 0,'state':{'OOMKilled':oom}})
                pipeline.save(folder/'evidence.json',{'inventory':[node],'events':[],'active_node':node,'exitstatus':None} if oom else complete([node]))
                (folder/'output.log').write_text('captured output')
                if not oom:(folder/'junit.xml').write_text('<testsuites/>')
                return 137 if oom else 0
            stack.enter_context(patch.object(pipeline,'container',side_effect=container))
            result=pipeline.suite('image',cell,'unused')
            self.assertEqual(calls,inventory)
            self.assertEqual([m['status'] for m in result['modules']],['blocked','complete'])
            self.assertEqual(result['executed'],1)
            self.assertFalse(result['complete'])
            self.assertFalse(result['retryable'])
            self.assertTrue((work/'progress.json').exists())

if __name__ == '__main__': unittest.main()
