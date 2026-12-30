# SPDX-License-Identifier: BSD-2-Clause
import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
from intelbrew.cli import apply_plan, attest
from intelbrew.ci import (_brew_install_args, _build_env, _generated_basename, _prepare_source_sets, _validate_source_bundle,
                         allowed_redistribution, build, notice_section_digest, permissive_license, require_ci_mac, runtime_closure,
                         source_bundle, transient_builds, verify)
from intelbrew.core import ROOT, Error, Planner, canonical_name, load_config, read_json
from intelbrew.publish import release_tag
from helpers import G, H, meta, record

class OperationTests(unittest.TestCase):
    def test_generated_names_remain_bounded_and_non_special(self):
        for original in ("", ".", "..", "é" * 250, "LICENSE_" + "a" * 250):
            name = _generated_basename(original)
            self.assertRegex(name, r"\A[A-Za-z0-9@+_.-]{1,200}\Z")
            self.assertNotIn(name, {".", ".."})
        self.assertEqual(_generated_basename("LICENSE.txt"), "LICENSE.txt")

    def plan(self,m,records=None):
        return Planner(lambda names:{n:copy.deepcopy(m[n]) for n in names}, records or {}).make(['tool'])
    def test_missing_package_prevents_every_install(self):
        p=self.plan({'tool':meta(runtime=['dep'],official=True),'dep':meta('dep')})
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.native') as native:
            with self.assertRaises(Error):apply_plan(p,{},load_config(),cache=Path(d)/'cache')
            native.assert_not_called()
    def test_attestation_failure_precedes_installs(self):
        r={'tool':record()};p=self.plan({'tool':meta()},r)
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.native') as native, patch('intelbrew.cli.download'),patch('intelbrew.cli.attest',side_effect=Error('bad signature')):
            with self.assertRaisesRegex(Error,'signature'):apply_plan(p,r,load_config(),cache=Path(d)/'cache')
            native.assert_not_called()
    def test_metadata_race_prevents_install(self):
        m=meta(official=True);p=self.plan({'tool':m});changed=copy.deepcopy(m);changed['formula_sha256']='c'*64
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.run'), patch('intelbrew.cli.native',return_value={'tool':changed}) as native:
            with self.assertRaisesRegex(Error,'state changed'):apply_plan(p,{},load_config(),cache=Path(d)/'cache')
            self.assertEqual(native.call_count,1)
    def test_already_installed_performs_no_install(self):
        m=meta(installed=True);p=self.plan({'tool':m})
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.native',return_value={'tool':m}) as native:
            apply_plan(p,{},load_config(),cache=Path(d)/'cache');self.assertEqual(native.call_count,1)
    def test_partial_failure_is_reported_not_rolled_back(self):
        nodes={'tool':meta(runtime=['dep'],official=True),'dep':meta('dep',official=True)};p=self.plan(nodes)
        def action(request,**kwargs):
            if request['mode']=='inspect':return nodes
            if request['mode']=='receipt':return {'tap':'homebrew/core','poured_from_bottle':True}
            if request['mode']=='install' and request['name']=='tool':raise Error('network failure')
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action):
            with self.assertRaisesRegex(Error,'Stopped after 1 package;'):apply_plan(p,{},load_config(),cache=Path(d)/'cache')
    def test_missing_libexec_adds_actionable_hint_on_install_failure(self):
        from intelbrew import cli
        nodes={'tool':meta(official=True)};p=self.plan(nodes)
        def action(request,**kwargs):
            if request['mode']=='inspect':return nodes
            if request['mode']=='install':raise Error('brew failed (1): see output')
        with tempfile.TemporaryDirectory() as d:
            prefix=Path(d)/'prefix';prefix.mkdir()
            with patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action), \
                 patch('intelbrew.cli.HOMEBREW_PREFIX',prefix),patch('intelbrew.cli.os.access',return_value=False):
                with self.assertRaisesRegex(Error,r'libexec is missing.*sudo mkdir -p .*libexec'):
                    cli.apply_plan(p,{},load_config(),cache=Path(d)/'cache')
            (prefix/'libexec').mkdir()
            with patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action), \
                 patch('intelbrew.cli.HOMEBREW_PREFIX',prefix),patch('intelbrew.cli.os.access',return_value=False):
                with self.assertRaises(Error) as ctx:
                    cli.apply_plan(p,{},load_config(),cache=Path(d)/'cache')
                self.assertNotIn('sudo mkdir -p',str(ctx.exception))
            (prefix/'libexec').rmdir()
            with patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action), \
                 patch('intelbrew.cli.HOMEBREW_PREFIX',prefix),patch('intelbrew.cli.os.access',return_value=True):
                with self.assertRaises(Error) as ctx:
                    cli.apply_plan(p,{},load_config(),cache=Path(d)/'cache')
                self.assertNotIn('sudo mkdir -p',str(ctx.exception))
    def test_upgrade_keeps_request_flags_of_installed_roots(self):
        nodes={'tool':meta(runtime=['dep','fresh'],official=True,installed_versions=['0.9']),
               'dep':meta('dep',official=True,installed_versions=['0.9']),'fresh':meta('fresh',official=True),
               'new':meta('new',official=True)}
        def flags(**kwargs):
            p=Planner(lambda names:{n:copy.deepcopy(nodes[n]) for n in names},{}).make(['tool','dep','new'])
            seen={}
            def action(request,**_):
                if request['mode']=='inspect':return nodes
                if request['mode']=='receipt':return {'tap':'homebrew/core','poured_from_bottle':True}
                seen[request['name']]=request['as_dependency']
            with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action),redirect_stdout(io.StringIO()):
                apply_plan(p,{},load_config(),cache=Path(d)/'cache',**kwargs)
            return seen
        # install: every named root is requested; only the pulled-in dependency is not.
        self.assertEqual(flags(),{'tool':False,'dep':False,'new':False,'fresh':True})
        # upgrade: roots that already have a keg keep whatever flag that keg has.
        self.assertEqual(flags(keep_request_flags=True),{'tool':True,'dep':True,'new':False,'fresh':True})
    def test_interrupt_reports_the_journal_and_exits_130_without_a_traceback(self):
        from intelbrew import cli
        nodes={'tool':meta(runtime=['dep'],official=True),'dep':meta('dep',official=True)};p=self.plan(nodes)
        def action(request,**kwargs):
            if request['mode']=='inspect':return nodes
            if request['mode']=='receipt':return {'tap':'homebrew/core','poured_from_bottle':True}
            if request['mode']=='install' and request['name']=='tool':raise KeyboardInterrupt
        err=io.StringIO()
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.cli.run'),patch('intelbrew.cli.native',side_effect=action),redirect_stderr(err):
            with self.assertRaises(KeyboardInterrupt):apply_plan(p,{},load_config(),cache=Path(d)/'cache')
            journal=[path for path in (Path(d)/'cache').iterdir() if path.name.startswith('transaction-')]
            self.assertEqual(len(journal),1)
            self.assertIn('Interrupted after 1 completed package;',err.getvalue())
            self.assertIn(f'Journal: {journal[0]}.',err.getvalue())
        err=io.StringIO()
        with patch.object(cli.platform,'system',return_value='Darwin'),patch.object(cli.platform,'machine',return_value='x86_64'), \
             patch.object(cli,'load_config',side_effect=KeyboardInterrupt),redirect_stderr(err):
            self.assertEqual(cli.main(['plan','tool']),130)
        self.assertIn('Interrupted.',err.getvalue())
    def test_attestation_identity_pinned(self):
        with patch('intelbrew.cli.shutil.which',return_value='/bin/gh'),patch('intelbrew.cli.run') as run:
            attest(Path('/file'), 'adriank1410/homebrew-intel',G);args=run.call_args.args[0]
            self.assertIn('--deny-self-hosted-runners',args);self.assertIn('refs/heads/main',args);self.assertIn(G,args)

    def test_attestation_token_is_scoped_to_subprocess_environment(self):
        with patch('intelbrew.cli.shutil.which',return_value='/bin/gh'), patch('intelbrew.cli.run') as run, patch.dict(os.environ, {}, clear=True):
            attest(Path('/file'), 'adriank1410/homebrew-intel', G, token='secret')
            args, kwargs = run.call_args
            self.assertNotIn('secret', args[0])
            self.assertEqual(kwargs['env']['GH_TOKEN'], 'secret')
            self.assertNotIn('GH_TOKEN', os.environ)

    def _attest_with(self, environ, *, logged_in):
        calls = []
        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            if args[:3] == ['gh', 'auth', 'token'] and not logged_in:
                raise Error('gh failed (1): no oauth token found for github.com')
            return ''
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), patch('intelbrew.cli.run', side_effect=fake_run), \
             patch.dict(os.environ, environ, clear=True):
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
        return calls

    def test_attestation_uses_homebrew_token_without_gh_login(self):
        # brew drops GH_TOKEN before it starts `brew intel` (#6014).
        calls = self._attest_with({'HOMEBREW_GITHUB_API_TOKEN': 'secret'}, logged_in=False)
        self.assertEqual([args[1] for args, _ in calls], ['auth', 'attestation'])
        self.assertEqual(calls[-1][1]['env']['GH_TOKEN'], 'secret')
        self.assertFalse(any('secret' in arg for args, _ in calls for arg in args))
        self.assertNotIn('echo', calls[0][1])

    def test_attestation_prefers_existing_gh_login(self):
        calls = self._attest_with({'HOMEBREW_GITHUB_API_TOKEN': 'old'}, logged_in=True)
        self.assertEqual([args[1] for args, _ in calls], ['auth', 'attestation'])
        self.assertIsNone(calls[-1][1]['env'])

    def test_attestation_prefers_gh_environment_token(self):
        for name in ('GH_TOKEN', 'GITHUB_TOKEN'):
            calls = self._attest_with({name: 'x', 'HOMEBREW_GITHUB_API_TOKEN': 'old'}, logged_in=False)
            self.assertEqual([args[1] for args, _ in calls], ['attestation'])
            self.assertIsNone(calls[0][1]['env'])

    def test_attestation_without_gh_login_explains_the_fix(self):
        failure = Error('gh failed (4): gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), patch.dict(os.environ, {}, clear=True), \
             patch('intelbrew.cli.run', side_effect=failure) as run:
            with self.assertRaisesRegex(Error, 'HOMEBREW_GITHUB_API_TOKEN'):
                attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 1)

    def test_attestation_output_captured_by_default(self):
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), patch('intelbrew.cli.run') as run:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertTrue(run.call_args.kwargs.get('capture', True))

    def test_attestation_output_echoed_when_verbose(self):
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), patch('intelbrew.cli.run') as run:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G, verbose=True)
            self.assertTrue(run.call_args.kwargs.get('capture', True))
            self.assertTrue(run.call_args.kwargs.get('echo'))

    def test_verbose_attestation_retries_actual_cli_network_error(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            calls = folder / 'calls'
            gh = folder / 'gh'
            gh.write_text(
                f'#!{sys.executable}\n'
                'import pathlib, sys\n'
                f'calls = pathlib.Path({str(calls)!r})\n'
                'workflow = sys.argv[sys.argv.index("--signer-workflow") + 1]\n'
                'first = not calls.exists()\n'
                'with calls.open("a") as handle: handle.write(workflow + "\\n")\n'
                'if first or workflow.endswith("/bottles.yml"):\n'
                '    print("public good verifier is not available", file=sys.stderr)\n'
                '    sys.exit(1)\n'
                'print("Verified attestation")\n'
            )
            gh.chmod(0o755)
            output = io.StringIO()
            with patch.dict(os.environ, {'PATH': str(folder) + os.pathsep + os.environ['PATH'],
                                         'INTELBREW_RETRY_DELAY': '0', 'INTELBREW_RETRY_ATTEMPTS': '3'}), \
                 redirect_stdout(output), redirect_stderr(output):
                attest(Path('/file'), 'adriank1410/homebrew-intel', G, verbose=True)
            self.assertEqual(len(calls.read_text().splitlines()), 2)
            self.assertTrue(all(line.endswith('/bottle-root.yml') for line in calls.read_text().splitlines()))
            self.assertIn('Verified attestation', output.getvalue())

    def test_attestation_retries_transient_public_good_verifier_initialization(self):
        transient = Error('gh failed (1): Error: failed to choose verifier based on provided bundle issuer: public good verifier is not available (initialization may have failed)')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[transient, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(sleep.call_args_list[0].args, (1,))

    def test_attestation_retries_failed_sigstore_verifier_initialization(self):
        # Sequoia Intel bottles run 50698480332: the first signer failed to
        # initialize Sigstore and the second reported the ambiguous message.
        init = Error('gh failed (1): error creating Sigstore verifier: no valid Sigstore verifiers could be initialized')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[init, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep'):
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            self.assertIn('bottle-root.yml', ' '.join(run.call_args_list[1].args[0]))

    def test_attestation_retries_sporadic_macos_certificate_rejection(self):
        # Sequoia Intel bottles run 52440188851: macOS rejected the
        # api.github.com certificate for the first signer only.
        tls = Error('gh failed (1): Error: Get "https://api.github.com/repos/x/y/attestations/sha256:abc": '
                    'tls: failed to verify certificate: x509: “*.github.com” certificate is not standards compliant')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[tls, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            self.assertIn('bottle-root.yml', ' '.join(run.call_args_list[1].args[0]))
            self.assertEqual([c.args for c in sleep.call_args_list], [(1,)])

    def test_attestation_does_not_retry_other_certificate_failures(self):
        for cause in ('certificate signed by unknown authority', 'certificate has expired or is not yet valid',
                      '“*.github.com” certificate is not trusted'):
            failure = Error(f'gh failed (1): tls: failed to verify certificate: x509: {cause}')
            with self.subTest(cause=cause), \
                 patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
                 patch('intelbrew.cli.run', side_effect=failure) as run, \
                 patch('intelbrew.core.time.sleep') as sleep:
                with self.assertRaisesRegex(Error, 'failed to verify certificate'):
                    attest(Path('/file'), 'adriank1410/homebrew-intel', G)
                self.assertEqual(run.call_count, 2)
                sleep.assert_not_called()

    def test_attestation_retries_transient_network_failure(self):
        transient = Error('gh failed (1): HTTP 503: Service Unavailable')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[transient, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(sleep.call_args_list[0].args, (1,))

    def test_attestation_does_not_retry_other_verification_failures(self):
        failure = Error('gh failed (1): signature verification failed')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[failure, failure]) as run, \
             patch('intelbrew.core.time.sleep') as sleep:
            with self.assertRaisesRegex(Error, 'signature verification failed'):
                attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            sleep.assert_not_called()

    def test_attestation_retries_pair_when_both_signers_fail_ambiguously(self):
        ambiguous = Error('gh failed (1): Error: verifying with issuer "sigstore.dev"')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[ambiguous, ambiguous, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "2", "INTELBREW_RETRY_ATTEMPTS": "3"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 3)
            self.assertIn('adriank1410/homebrew-intel/.github/workflows/bottle-root.yml', run.call_args_list[2].args[0])
            self.assertEqual([c.args for c in sleep.call_args_list], [(2,)])

    def test_old_release_falls_back_without_waiting(self):
        ambiguous = Error('gh failed (1): Error: verifying with issuer "sigstore.dev"')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[ambiguous, None]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "2"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            self.assertIn('adriank1410/homebrew-intel/.github/workflows/bottles.yml', run.call_args_list[1].args[0])
            sleep.assert_not_called()

    def test_persistent_ambiguous_failure_stays_fail_closed_and_names_both_signers(self):
        ambiguous = Error('gh failed (1): Error: verifying with issuer "sigstore.dev"')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=ambiguous) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "2", "INTELBREW_RETRY_ATTEMPTS": "3"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            with self.assertRaises(Error) as caught:
                attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 6)
            self.assertEqual([c.args for c in sleep.call_args_list], [(2,), (4,)])
            self.assertIn('bottle-root.yml: gh failed', str(caught.exception))
            self.assertIn('bottles.yml: gh failed', str(caught.exception))

    def test_mixed_signer_failures_end_after_one_round(self):
        ambiguous = Error('gh failed (1): Error: verifying with issuer "sigstore.dev"')
        failure = Error('gh failed (1): signature verification failed')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=[ambiguous, failure]) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "2", "INTELBREW_RETRY_ATTEMPTS": "3"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            with self.assertRaisesRegex(Error, 'signature verification failed'):
                attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            sleep.assert_not_called()

    def test_single_attempt_setting_disables_pair_retry(self):
        ambiguous = Error('gh failed (1): Error: verifying with issuer "sigstore.dev"')
        with patch('intelbrew.cli.shutil.which', return_value='/bin/gh'), \
             patch('intelbrew.cli.run', side_effect=ambiguous) as run, \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "2", "INTELBREW_RETRY_ATTEMPTS": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            with self.assertRaises(Error):
                attest(Path('/file'), 'adriank1410/homebrew-intel', G)
            self.assertEqual(run.call_count, 2)
            sleep.assert_not_called()

    def test_no_attestation_bypass_without_gh(self):
        with patch('intelbrew.cli.shutil.which',return_value=None),self.assertRaises(Error):attest(Path('/file'),'adriank1410/homebrew-intel',G)
    def test_ci_refuses_normal_machine(self):
        with patch.dict(os.environ,{},clear=True),self.assertRaises(Error):require_ci_mac()
    def test_ci_refuses_self_hosted(self):
        env={'GITHUB_ACTIONS':'true','RUNNER_ENVIRONMENT':'self-hosted','RUNNER_OS':'macOS','RUNNER_ARCH':'X64'}
        with patch.dict(os.environ,env,clear=True),self.assertRaises(Error):require_ci_mac()
    def test_ci_accepts_correct_runner_identity(self):
        env={'GITHUB_ACTIONS':'true','RUNNER_ENVIRONMENT':'github-hosted','RUNNER_OS':'macOS','RUNNER_ARCH':'X64','INTELBREW_CORE_COMMIT':G,'GITHUB_SHA':G}
        with patch.dict(os.environ,env,clear=True):require_ci_mac()
    def test_permissive_declared_license(self):
        for license in ['MIT','BSD-2-Clause','MIT OR Apache-2.0']:allowed_redistribution(meta(license=license),load_config())
    def test_tor_license_combination_including_ncsa_is_allowed(self):
        allowed_redistribution(meta(license={'all_of': ['BSD-2-Clause', 'BSD-3-Clause', 'MIT', 'NCSA']}), load_config())
    def test_source_required_licenses_are_allowed_with_obligations(self):
        for license in ['GPL-3.0-only','LGPL-2.1-or-later','AGPL-3.0-only','MPL-2.0','libtiff','libpng-2.0','GFDL-1.3-no-invariants-only']:
            with self.subTest(license=license):self.assertEqual(allowed_redistribution(meta(license=license),load_config()),(license,))
    def test_any_of_uses_supported_branch_and_all_of_combines_obligations(self):
        cfg=load_config()
        self.assertEqual(allowed_redistribution(meta(license={'any_of':['MIT','GPL-3.0-only']}),cfg),())
        self.assertEqual(allowed_redistribution(meta(license={'all_of':['MIT','GPL-3.0-only','MPL-2.0']}),cfg),('GPL-3.0-only','MPL-2.0'))
    def test_spdx_string_precedence_parentheses_and_exact_with(self):
        cfg=load_config()
        cases={
            'MIT AND GPL-2.0-only':('GPL-2.0-only',),
            'GPL-2.0-only OR GPL-3.0-only':('GPL-2.0-only',),
            'MIT OR GPL-2.0-only AND MPL-2.0':(),
            '(MIT OR GPL-2.0-only) AND MPL-2.0':('MPL-2.0',),
            'Apache-2.0 WITH LLVM-exception':('Apache-2.0 WITH LLVM-exception',),
            '(GPL-2.0-only OR GPL-3.0-only) AND MPL-2.0':('GPL-2.0-only','MPL-2.0'),
        }
        for expression,requirements in cases.items():
            with self.subTest(expression=expression):
                self.assertEqual(allowed_redistribution(meta(license=expression),cfg),requirements)
    def test_spdx_string_rejects_unknown_or_malformed_compounds(self):
        cfg=load_config()
        expressions=['MIT AND Unknown','MIT OR','OR MIT','MIT WITH unknown','(MIT OR GPL-2.0-only',
                     'MIT GPL-2.0-only','MIT WITH LLVM-exception WITH LLVM-exception',
                     '(Apache-2.0) WITH LLVM-exception','MIT and GPL-2.0-only',
                     '('*13+'MIT'+')'*13,' OR '.join(['MIT']*129)]
        for expression in expressions:
            with self.subTest(expression=expression),self.assertRaises(Error):
                allowed_redistribution(meta(license=expression),cfg)
    def test_exact_reviewed_license_exception(self):
        expression={'GPL-2.0-only':{'with':'Classpath-exception-2.0'}}
        self.assertEqual(allowed_redistribution(meta(license=expression),load_config()),('GPL-2.0-only WITH Classpath-exception-2.0',))
        for expression in [None,'Proprietary',{'GPL-2.0-only':{'with':'unknown'}},{'all_of':['MIT','Proprietary']}]:
            with self.subTest(license=expression),self.assertRaises(Error):allowed_redistribution(meta(license=expression),load_config())
    def test_remaining_installed_spdx_families_are_source_supported(self):
        cfg=load_config()
        tokens=['AML-glslang','APSL-1.0','BSD-2-Clause-Darwin','BSD-2-Clause-Patent','BSD-2-Clause-Views',
                'BSD-3-Clause-Open-MPI','BSD-4-Clause-UC','EPL-1.0','EUPL-1.2','FSFULLR','GFDL-1.3-only',
                'HPND','HPND-sell-variant','ISC-Veillard','ImageMagick','Info-ZIP','JasPer-2.0','LZMA-SDK-9.22','MIT-CMU',
                'MIT-Khronos-old','MIT-Modern-Variant','NCL','OLDAP-2.8','Ruby','SGI-B-2.0','SSH-OpenSSH',
                'SunPro','TCL','Unicode-DFS-2015','Unicode-TOU','X11-distribute-modifications-variant','public_domain']
        for token in tokens:
            with self.subTest(token=token):self.assertEqual(allowed_redistribution(meta(license=token),cfg),(token,))
        self.assertEqual(allowed_redistribution(meta(license={'Apache-2.0':{'with':'LLVM-exception'}}),cfg),('Apache-2.0 WITH LLVM-exception',))
        for token in ['CC-PDDC','blessing']:
            with self.subTest(token=token):self.assertEqual(allowed_redistribution(meta(license=token),cfg),())
    def test_libxml2_expression_requires_the_source_bundle(self):
        # The installed Copyright file only points at dict.c and list.c for this notice.
        self.assertEqual(allowed_redistribution(meta(name='libxml2',license={'all_of':['MIT','ISC-Veillard']}),load_config()),('ISC-Veillard',))
    def test_current_special_recipe_expressions_except_nmap_are_supported(self):
        cfg=load_config()
        expressions=[{'all_of':['BSD-4-Clause-UC','APSL-1.0']},
                     {'all_of':['GFDL-1.3-only','GPL-2.0-only','GPL-3.0-only','LGPL-2.1-only','LGPL-3.0-only']},
                     'Info-ZIP']
        for expression in expressions:
            with self.subTest(expression=expression):self.assertTrue(allowed_redistribution(meta(license=expression),cfg))
        nmap=meta(name='nmap',license='cannot_represent',formula_sha256='75ebf9e178c521a5ce5723abdd6a7f89519b301eee784e729f8ec1101102d03a')
        self.assertEqual(allowed_redistribution(nmap,cfg),('Nmap-Public-Source-License',))
        for changed in [{**nmap,'name':'other'},{**nmap,'license':'unknown'},{**nmap,'formula_sha256':'c'*64},
                        {**nmap,'formula_sha256':'00a1d74c9e243d46184a8b5e8537f8ff4200b0928f78e8898545383475a820f7'},
                        {**nmap,'formula_sha256':'54b920f77770308a11532d12645bd95151dc3e5bf873a52f47a89c137422890f'},
                        {**nmap,'formula_sha256':'a89ce9706632ebd88561c8ec32da8ab561813deaf8e388fe13ba94dfb11c7c11'}]:
            with self.assertRaises(Error):allowed_redistribution(changed,cfg)
    def test_license_review_exact_hash(self):
        cfg=load_config();cfg['redistribution_exceptions']['tool']={'formula_sha256':H,'review':'Explicit upstream distribution obligations reviewed for this exact recipe.'}
        allowed_redistribution(meta(license='Proprietary',formula_sha256=H),cfg)
        with self.assertRaises(Error):allowed_redistribution(meta(license='Proprietary',formula_sha256='c'*64),cfg)
    def test_runtime_closure_excludes_build_and_test(self):
        nodes={'tool':meta(runtime=['dep'],build=['cmake'],test=['check']),'dep':meta('dep',runtime=['lib']),'lib':meta('lib')}
        self.assertEqual(runtime_closure('tool',nodes),['dep','lib'])

    def test_transient_llvm_is_only_allowed_for_an_isolated_build_edge(self):
        plan = {'roots': ['fastfetch'], 'nodes': {
            'fastfetch': meta('fastfetch', build=['llvm']),
            'llvm': meta('llvm', provider='build'),
        }}
        self.assertEqual(transient_builds(plan), {'llvm'})
        self.assertEqual(_brew_install_args('llvm', {'llvm'}),
                         ['brew', 'install', '--build-from-source', '--no-ask', 'homebrew/core/llvm'])
        self.assertEqual(_brew_install_args('fastfetch', {'llvm'}),
                         ['brew', 'install', '--build-bottle', '--no-ask', 'homebrew/core/fastfetch'])
        for edge in ('runtime', 'test'):
            dependent = meta('fastfetch', **{edge: ['llvm']})
            plan['nodes']['fastfetch'] = dependent
            self.assertEqual(transient_builds(plan), set(), edge)
            plan['nodes']['fastfetch'] = meta('fastfetch', build=['llvm'])
        plan['roots'] = ['llvm']
        self.assertEqual(transient_builds(plan), set())

    def test_runtime_edge_inside_the_build_toolchain_does_not_bottle_llvm(self):
        plan = {'roots': ['deno'], 'nodes': {
            'deno': meta('deno', build=['lld', 'llvm'], provider='build'),
            'lld': meta('lld', runtime=['llvm'], provider='build'),
            'llvm': meta('llvm', provider='build'),
        }}
        transient = transient_builds(plan)
        self.assertEqual(transient, {'lld', 'llvm'})
        self.assertEqual(_brew_install_args('llvm', transient),
                         ['brew', 'install', '--build-from-source', '--no-ask', 'homebrew/core/llvm'])
        self.assertEqual(_brew_install_args('lld', transient),
                         ['brew', 'install', '--build-from-source', '--no-ask', 'homebrew/core/lld'])
        self.assertEqual(_brew_install_args('deno', transient),
                         ['brew', 'install', '--build-bottle', '--no-ask', 'homebrew/core/deno'])
        published = {'roots': ['deno'], 'nodes': {
            'deno': meta('deno', runtime=['llvm'], provider='build'),
            'llvm': meta('llvm', provider='build'),
        }}
        self.assertEqual(transient_builds(published), set())
    def test_source_collection_uses_a_fresh_cache_per_package(self):
        with tempfile.TemporaryDirectory() as d,patch('intelbrew.ci.native',side_effect=lambda request,**kwargs:{'name':request['name']}) as native:
            caches,sources=_prepare_source_sets(['dep','tool'],Path(d))
            self.assertEqual(sources,{'dep':{'name':'dep'},'tool':{'name':'tool'}})
            self.assertNotEqual(caches['dep'],caches['tool'])
            for call,name in zip(native.call_args_list,['dep','tool']):
                self.assertEqual(call.kwargs,{'ci':True,'cache':caches[name]});self.assertTrue(caches[name].is_dir())
                self.assertEqual(_build_env(caches[name])['HOMEBREW_CACHE'],str(caches[name]))

    def test_release_name_no_mutable_latest(self):
        self.assertEqual(release_tag('python@3.14','123','2'),'intel-123-2-python-at-3.14')
        for root,run_id,attempt in [('foo','bad','2'),('../foo','123','1'),('foo','123','')]:
            with self.assertRaises(Error):release_tag(root,run_id,attempt)
    def test_ruby_guard_blocks_before_original_build(self):
        script='''require ARGV.fetch(0)\nclass InstallerFixture\n  def build; raise "ORIGINAL BUILD WAS EXECUTED"; end\nend\nInstallerFixture.prepend(IntelbrewBottleOnly)\nbegin\n  InstallerFixture.new.build\n  abort "guard absent"\nrescue IntelbrewBottleOnly::SourceBuildRefused\n  puts "source blocked"\nend\n'''
        result=subprocess.run(['ruby','-e',script,str(ROOT/'libexec/bottle_only.rb')],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'source blocked')

class LicenseFormatTests(unittest.TestCase):
    def test_real_simdutf_dual_license(self):
        allowed_redistribution(meta(license={'any_of':['Apache-2.0','MIT']}),load_config())
    def test_nested_all_of_and_any_of(self):
        allowed_redistribution(meta(license={'all_of':['BSD-2-Clause',{'any_of':['MIT','ISC']}]}),load_config())
    def test_invalid_or_unreviewed_license_expressions(self):
        expressions=['MIT OR','AND MIT','MIT MIT','(MIT','MIT)','MIT | ISC','MIT WITH unknown','',{}, {'any_of':[]},{'any_of':'MIT'},{'any_of':['MIT','GPL-3.0-only']},{'unknown':['MIT']},{'any_of':['MIT'],'extra':[]},None,3,True]
        for expression in expressions:
            with self.subTest(expression=expression):self.assertFalse(permissive_license(expression,set(load_config()['permissive_license_tokens'])))
    def test_parenthesized_spdx_string(self):
        self.assertTrue(permissive_license('MIT OR (BSD-2-Clause AND Apache-2.0)',set(load_config()['permissive_license_tokens'])))
    def test_nesting_is_bounded(self):
        expression='MIT'
        for _ in range(14):expression={'all_of':[expression]}
        self.assertFalse(permissive_license(expression,{'MIT'}))

class SourceBundleTests(unittest.TestCase):
    def _replace_member(self,bundle,name,replacement):
        with tarfile.open(bundle,'r:gz') as source:
            entries=[(member,source.extractfile(member).read() if member.isfile() else None) for member in source]
        with tarfile.open(bundle,'w:gz') as target:
            for member,data in entries:
                if member.name==name:data=replacement;member.size=len(data)
                target.addfile(member,io.BytesIO(data) if data is not None else None)
    def _fixture(self,folder,*,zip_source=False,notice=True,notice_name=None):
        recipe=folder/'tool.rb';recipe.write_text('class Tool < Formula\nend\n')
        source=folder/('source.zip' if zip_source else 'source.tar.gz')
        notice_name=notice_name or 'tool/COPYING'
        if zip_source:
            with zipfile.ZipFile(source,'w') as archive:
                archive.writestr(notice_name if notice else 'tool/main.c',b'license text')
        else:
            with tarfile.open(source,'w:gz') as archive:
                data=b'license text';member=tarfile.TarInfo(notice_name if notice else 'tool/main.c');member.size=len(data);archive.addfile(member,io.BytesIO(data))
        item=meta(license='GPL-3.0-only',formula_sha256=hashlib.sha256(recipe.read_bytes()).hexdigest())
        sources={'formula_sha256':item['formula_sha256'],'formula_path':str(recipe),'resources':[{'label':'main','url':'https://example.test/source','path':str(source),'sha256':hashlib.sha256(source.read_bytes()).hexdigest()}]}
        return item,sources
    def test_source_required_bundle_copies_and_validates_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder)
            patch_file=folder/'fix.patch';patch_file.write_text('raw patch resource')
            sources['resources'].append({'label':'patch-0','url':'https://example.test/fix.patch','path':str(patch_file),'sha256':hashlib.sha256(patch_file.read_bytes()).hexdigest()})
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            _validate_source_bundle(bundle,rec,load_config())
            with tarfile.open(bundle) as archive:
                index=json.load(archive.extractfile('sources.json'))
                self.assertEqual(index['license_requirements'],['GPL-3.0-only']);self.assertEqual(len(index['notices']),1)
                self.assertIn(f'https://github.com/Homebrew/brew/tree/{G}',archive.extractfile('BUILDING.txt').read().decode())
            with self.assertRaisesRegex(Error,'identity mismatch'):
                _validate_source_bundle(bundle,{**rec,'core_commit':'b'*40},load_config())
            self._replace_member(bundle,'recipe/tool.rb',b'changed recipe')
            with self.assertRaisesRegex(Error,'recipe checksum'):_validate_source_bundle(bundle,rec,load_config())

    def test_source_required_bundle_copies_spdx_license_directory_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder,notice_name='tool/LICENSES/GPL-3.0-only.txt')
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            _validate_source_bundle(bundle,rec,load_config())
            with tarfile.open(bundle) as archive:
                index=json.load(archive.extractfile('sources.json'))
            self.assertEqual(index['notices'][0]['source'],'tool/LICENSES/GPL-3.0-only.txt')

    def test_source_required_bundle_uses_pinned_readme_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder,notice_name='tool/README')
            with self.assertRaisesRegex(Error,'license notice missing from main source archive'):
                source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            pinned={'tool/README':hashlib.sha256(b'license text').hexdigest()}
            out=folder/'out';out.mkdir()
            bundle=source_bundle('tool',item,sources,out,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',),notice_members=pinned)
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            _validate_source_bundle(bundle,rec,load_config())
            with tarfile.open(bundle) as archive:
                index=json.load(archive.extractfile('sources.json'))
            self.assertEqual([n['source'] for n in index['notices']],['tool/README'])
            changed=folder/'changed';changed.mkdir()
            with self.assertRaisesRegex(Error,'pinned source license notice tool/README missing or changed'):
                source_bundle('tool',item,sources,changed,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',),notice_members={'tool/README':'b'*64})

    def test_pinned_readme_license_section_is_version_independent(self):
        section = (
            "COPYRIGHT AND LICENSE\n\n"
            "Copyright 2003-2026, Phil Harvey\n\n"
            "This is free software; you can redistribute it and/or modify it under the\n"
            "same terms as Perl itself (either the Perl Artistic License or GPL).\n"
        )
        digest = hashlib.sha256(section.encode()).hexdigest()
        pin = {"Image-ExifTool-*/README": {
            "sha256": digest,
            "section_start": "COPYRIGHT AND LICENSE",
            "section_end": "DISTRIBUTION FILES",
        }}
        def readme(version, extra, license_text=section):
            return (f"ExifTool {version}\n{extra}\n\n{license_text}\nDISTRIBUTION FILES\nlist\n").encode()
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            recipe=folder/'tool.rb';recipe.write_text('class Tool < Formula\nend\n')
            item=meta(license='GPL-3.0-only',formula_sha256=hashlib.sha256(recipe.read_bytes()).hexdigest())
            def make_sources(version, data):
                source=folder/f'source-{version}.tar.gz'
                with tarfile.open(source,'w:gz') as archive:
                    member=tarfile.TarInfo(f'Image-ExifTool-{version}/README');member.size=len(data)
                    archive.addfile(member,io.BytesIO(data))
                return {'formula_sha256':item['formula_sha256'],'formula_path':str(recipe),
                        'resources':[{'label':'main','url':'https://example.test/source','path':str(source),
                                      'sha256':hashlib.sha256(source.read_bytes()).hexdigest()}]}
            for version, extra in (("13.55", "supported types v1"), ("13.65", "supported types v2 and new args")):
                out=folder/f'out-{version}';out.mkdir()
                data=readme(version, extra)
                if version == "13.65":
                    # Trailing spaces and CRLF around an unchanged license section still pass.
                    data=data.replace(b"GPL).\n", b"GPL).  \r\n")
                bundle=source_bundle('tool',item,make_sources(version, data),out,item['formula_sha256'][:40],G,
                                     requirements=('GPL-3.0-only',),notice_members=pin)
                rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
                _validate_source_bundle(bundle,rec,load_config())
                with tarfile.open(bundle) as archive:
                    index=json.load(archive.extractfile('sources.json'))
                self.assertEqual(index['notices'][0]['source'], f'Image-ExifTool-{version}/README')
            changed=folder/'changed';changed.mkdir()
            changed_text=readme("13.70", "later release", license_text=section.replace("or GPL", "or MIT"))
            with self.assertRaisesRegex(Error, r'pinned source license notice Image-ExifTool-\*/README missing or changed'):
                source_bundle('tool',item,make_sources("13.70", changed_text),changed,item['formula_sha256'][:40],G,
                              requirements=('GPL-3.0-only',),notice_members=pin)

    def test_notice_section_digest_normalizes_whitespace_and_rejects_text_changes(self):
        section = "COPYRIGHT AND LICENSE\n\nCopyright 2003-2026, Phil Harvey\n\nPerl terms.\n"
        expected = hashlib.sha256(section.encode()).hexdigest()
        padded = b"intro\r\n\r\nCOPYRIGHT AND LICENSE  \r\n\r\nCopyright 2003-2026, Phil Harvey\r\n\r\nPerl terms.  \r\n\r\nDISTRIBUTION FILES\r\n"
        self.assertEqual(notice_section_digest(padded, "COPYRIGHT AND LICENSE", "DISTRIBUTION FILES"), expected)
        self.assertEqual(
            notice_section_digest(b"intro\n\n" + section.encode() + b"\nDISTRIBUTION FILES\n",
                                  "COPYRIGHT AND LICENSE", "DISTRIBUTION FILES"),
            expected)
        changed = b"COPYRIGHT AND LICENSE\n\nDifferent terms.\n\nDISTRIBUTION FILES\n"
        self.assertNotEqual(notice_section_digest(changed, "COPYRIGHT AND LICENSE", "DISTRIBUTION FILES"), expected)
        with self.assertRaisesRegex(Error, "section markers missing or changed"):
            notice_section_digest(b"No license heading here.\n", "COPYRIGHT AND LICENSE", "DISTRIBUTION FILES")
        duplicate_end = (
            b"COPYRIGHT AND LICENSE\n\nPerl terms.\n\nDISTRIBUTION FILES\n"
            b"extra license terms.\n\nDISTRIBUTION FILES\n"
        )
        with self.assertRaisesRegex(Error, "section end is not unique"):
            notice_section_digest(duplicate_end, "COPYRIGHT AND LICENSE", "DISTRIBUTION FILES")

    def test_source_notice_artifacts_sanitize_and_preserve_colliding_paths(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder)
            source=Path(sources['resources'][0]['path'])
            notice_paths=('tool/LICENSE_a,js', 'tool/LICENSE_a js', 'tool/LICENSE_aéjs')
            with tarfile.open(source, 'w:gz') as archive:
                for index, name in enumerate(notice_paths):
                    data=f'license text {index}'.encode()
                    member=tarfile.TarInfo(name);member.size=len(data)
                    archive.addfile(member, io.BytesIO(data))
            sources['resources'][0]['sha256']=hashlib.sha256(source.read_bytes()).hexdigest()
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            _validate_source_bundle(bundle,rec,load_config())
            with tarfile.open(bundle) as archive:
                index=json.load(archive.extractfile('sources.json'))
            self.assertEqual([item['source'] for item in index['notices']],list(notice_paths))
            filenames=[item['filename'] for item in index['notices']]
            self.assertEqual(len(set(filenames)),len(filenames))
            for filename in filenames:
                self.assertRegex(filename,re.compile(r'upstream-notices/[A-Za-z0-9@+_.-]+\Z'))
    def test_candidate_validation_hashes_indexed_source_archives(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder)
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            self._replace_member(bundle,'inputs/000-source.tar.gz',b'changed source')
            with self.assertRaisesRegex(Error,'resource checksum'):_validate_source_bundle(bundle,rec,load_config())
    def test_candidate_validation_rejects_changed_build_instructions(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder)
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            self._replace_member(bundle,'BUILDING.txt',b'brew install something-else')
            with self.assertRaisesRegex(Error,'instructions mismatch'):_validate_source_bundle(bundle,rec,load_config())
    def test_pinned_nmap_exception_still_requires_a_valid_source_bundle(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder);recipe=folder/'nmap.rb';Path(sources['formula_path']).rename(recipe)
            sha=hashlib.sha256(recipe.read_bytes()).hexdigest();item.update(name='nmap',license='cannot_represent',formula_sha256=sha)
            sources.update(formula_sha256=sha,formula_path=str(recipe))
            cfg=load_config();cfg['source_required_formula_exceptions']['nmap']['formula_sha256']=sha
            requirements=allowed_redistribution(item,cfg)
            bundle=source_bundle('nmap',item,sources,folder,sha[:40],G,requirements=requirements)
            rec=record(name='nmap',formula_sha256=sha,core_commit=sha[:40],license='cannot_represent')
            _validate_source_bundle(bundle,rec,cfg)
    def test_build_input_executable_mode_is_indexed_and_verified(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder);helper=folder/'helper.sh'
            helper.write_bytes(b'#!/bin/sh\nexit 0\n');helper.chmod(0o755)
            entry={'path':str(helper),'label':'cargo/git/checkouts/repo/rev/helper.sh',
                   'sha256':hashlib.sha256(helper.read_bytes()).hexdigest(),'size':helper.stat().st_size,'mode':0o755}
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,
                                 requirements=('GPL-3.0-only',),build_sources=[entry])
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            with tarfile.open(bundle) as archive:
                index=json.load(archive.extractfile('sources.json'))
                self.assertEqual(index['build_sources'][0]['mode'],0o755)
                self.assertEqual(archive.getmember(index['build_sources'][0]['filename']).mode,0o755)
            _validate_source_bundle(bundle,rec,load_config())
            index['build_sources'][0]['mode']=0o644
            self._replace_member(bundle,'sources.json',json.dumps(index).encode())
            with self.assertRaisesRegex(Error,'mode'):_validate_source_bundle(bundle,rec,load_config())
    def test_infozip_build_instructions_mark_the_patched_distribution(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder);item['license']='Info-ZIP'
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('Info-ZIP',))
            with tarfile.open(bundle) as archive:
                text=archive.extractfile('BUILDING.txt').read().decode()
            self.assertIn('not an unmodified upstream Info-ZIP release',text)
    def test_source_required_bundle_rejects_missing_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder,zip_source=True,notice=False)
            with self.assertRaisesRegex(Error,'notice missing'):source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
    def test_source_required_bundle_rejects_auxiliary_notice_without_main_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder,zip_source=True,notice=False)
            auxiliary=folder/'auxiliary.tar.gz'
            with tarfile.open(auxiliary,'w:gz') as archive:
                data=b'auxiliary license';member=tarfile.TarInfo('dep/LICENSE');member.size=len(data)
                archive.addfile(member,io.BytesIO(data))
            sources['resources'].append({'label':'patch-0','url':'https://example.test/auxiliary','path':str(auxiliary),'sha256':hashlib.sha256(auxiliary.read_bytes()).hexdigest()})
            with self.assertRaisesRegex(Error,'notice missing'):
                source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))

    def test_source_required_bundle_rejects_notice_relabelled_as_auxiliary(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder)
            auxiliary=folder/'auxiliary.tar.gz'
            with tarfile.open(auxiliary,'w:gz') as archive:
                data=b'auxiliary license';member=tarfile.TarInfo('dep/LICENSE');member.size=len(data)
                archive.addfile(member,io.BytesIO(data))
            sources['resources'].append({'label':'patch-0','url':'https://example.test/auxiliary','path':str(auxiliary),'sha256':hashlib.sha256(auxiliary.read_bytes()).hexdigest()})
            bundle=source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))
            rec=record(formula_sha256=item['formula_sha256'],core_commit=item['formula_sha256'][:40],license='GPL-3.0-only')
            with tarfile.open(bundle) as archive:index=json.load(archive.extractfile('sources.json'))
            index['notices'][0]['resource']=[]
            self._replace_member(bundle,'sources.json',json.dumps(index).encode())
            with self.assertRaisesRegex(Error,'notice resource'):_validate_source_bundle(bundle,rec,load_config())
            index['notices'][0]['resource']='inputs/001-auxiliary.tar.gz'
            self._replace_member(bundle,'sources.json',json.dumps(index).encode())
            with self.assertRaisesRegex(Error,'notice.*main'):_validate_source_bundle(bundle,rec,load_config())
    def test_zip_symlink_is_not_accepted_as_notice(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);item,sources=self._fixture(folder,zip_source=True)
            source=Path(sources['resources'][0]['path'])
            with zipfile.ZipFile(source,'w') as archive:
                member=zipfile.ZipInfo('COPYING');member.external_attr=0o120777<<16;archive.writestr(member,b'target')
            sources['resources'][0]['sha256']=hashlib.sha256(source.read_bytes()).hexdigest()
            with self.assertRaisesRegex(Error,'notice missing'):source_bundle('tool',item,sources,folder,item['formula_sha256'][:40],G,requirements=('GPL-3.0-only',))

    def test_sync_registry_fetches_and_checks_out_origin_main(self):
        from intelbrew.ci import sync_registry
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
             patch("intelbrew.ci.run") as mock_run, \
             patch("intelbrew.ci.shutil.rmtree") as mock_rmtree:
            mock_run.side_effect = lambda args, **kw: "b" * 40 if "rev-parse" in args else ""
            result = sync_registry()
            self.assertEqual(result, "b" * 40)
            mock_run.assert_any_call(["git", "fetch", "--depth=1", "origin", "main"], cwd=ROOT)
            mock_run.assert_any_call(["git", "checkout", "b" * 40, "--", "registry"], cwd=ROOT)
            mock_rmtree.assert_called_once_with(ROOT / "registry", ignore_errors=True)

    def test_sync_registry_specific_commit_skips_fetch_if_present(self):
        from intelbrew.ci import sync_registry
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
             patch("subprocess.run") as mock_subproc, \
             patch("intelbrew.ci.run") as mock_run, \
             patch("intelbrew.ci.shutil.rmtree") as mock_rmtree:
            mock_subproc.return_value.returncode = 0
            result = sync_registry("c" * 40)
            self.assertEqual(result, "c" * 40)
            mock_run.assert_called_once_with(["git", "checkout", "c" * 40, "--", "registry"], cwd=ROOT)
            mock_rmtree.assert_called_once_with(ROOT / "registry", ignore_errors=True)

    def test_sync_registry_retries_fetch_on_transient_failure(self):
        from intelbrew.ci import sync_registry
        calls = []
        def fake_run(args, **kw):
            if "fetch" in args:
                calls.append("fetch")
                if len(calls) < 2:
                    raise Error("transient network failure")
                return ""
            if "rev-parse" in args:
                return "d" * 40
            return ""
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
             patch("intelbrew.ci.run", side_effect=fake_run) as mock_run, \
             patch("intelbrew.ci.shutil.rmtree"):
            result = sync_registry()
            self.assertEqual(result, "d" * 40)
            self.assertEqual(calls, ["fetch", "fetch"])

    def test_sync_registry_disabled_outside_ci(self):
        from intelbrew.ci import sync_registry
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}, clear=True), \
             patch("intelbrew.ci.run") as mock_run:
            result = sync_registry()
            self.assertEqual(result, "0" * 40)
            mock_run.assert_not_called()

    def test_build_skips_compilation_when_root_already_in_synced_registry(self):
        from intelbrew.ci import build
        env = {
            "GITHUB_ACTIONS": "true",
            "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64",
            "INTELBREW_CORE_COMMIT": "a" * 40,
            "GITHUB_SHA": "b" * 40,
        }
        with tempfile.TemporaryDirectory() as d, \
             patch.dict(os.environ, env, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={"simdutf": record(name="simdutf")}), \
             patch("intelbrew.ci.native", return_value={"simdutf": meta(name="simdutf")}), \
             patch("intelbrew.ci.run") as mock_run:
            out = Path(d) / "candidate"
            build("simdutf", out)
            manifest = json.loads((out / "manifest.json").read_text())
            self.assertEqual(manifest["packages"], [])
            self.assertEqual(manifest["registry_commit"], "c" * 40)
            self.assertFalse(manifest["verified"])
            mock_run.assert_not_called()

    def test_build_keeps_isolated_llvm_transient(self):
        with tempfile.NamedTemporaryFile(suffix=".rb", delete=False) as temporary_recipe:
            recipe = Path(temporary_recipe.name)
        self.addCleanup(recipe.unlink, missing_ok=True)
        recipe.write_text("class Fastfetch < Formula\nend\n")
        recipe_sha = hashlib.sha256(recipe.read_bytes()).hexdigest()
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "123", "RUNNER_TEMP": "",
        }
        metadata = {
            "llvm": meta("llvm"),
            "fastfetch": meta("fastfetch", formula_sha256=recipe_sha, build=["llvm"]),
        }
        def fake_read_json(path):
            if Path(path) == ROOT / "policy/targets.json": return {"formulae": ["fastfetch"]}
            return json.loads(Path(path).read_text())
        def fake_run(args, **kwargs):
            if args[1:2] == ["bottle"]:
                cwd=Path(kwargs["cwd"]);bottle=cwd / "fastfetch--1.0.sequoia.bottle.tar.gz"
                with tarfile.open(bottle, "w:gz") as archive:
                    for name, data in (
                        ("fastfetch/1.0/.brew/fastfetch.rb", recipe.read_bytes()),
                        ("fastfetch/1.0/INSTALL_RECEIPT.json", json.dumps({"source": {"tap": "homebrew/core"}, "built_as_bottle": True}).encode()),
                    ):
                        member=tarfile.TarInfo(name);member.size=len(data);archive.addfile(member,io.BytesIO(data))
                sha=hashlib.sha256(bottle.read_bytes()).hexdigest()
                (cwd / "fastfetch.bottle.json").write_text(json.dumps({"formula": {"bottle": {"cellar": ":any_skip_relocation", "tags": {"sequoia": {"sha256": sha}}}}}))
        def fake_native(request, **kwargs):
            if request["mode"] == "inspect":return {name:metadata[name] for name in request["names"]}
            return {}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {**env, "RUNNER_TEMP": d}, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={}), \
             patch("intelbrew.ci.read_json", side_effect=fake_read_json), patch("intelbrew.ci.run", side_effect=fake_run) as run, \
             patch("intelbrew.ci._prepare_source_sets", return_value=({"llvm": Path(d), "fastfetch": Path(d)}, {"llvm": {}, "fastfetch": {"formula_sha256": recipe_sha, "recipe_sha256": recipe_sha, "formula_path": str(recipe), "resources": []}})), \
             patch("intelbrew.ci._build_env", return_value={}), patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.collect_build_sources", return_value={"files": []}):
            out = Path(d) / "candidate"
            build("fastfetch", out)
            manifest=json.loads((out / "manifest.json").read_text())
            self.assertEqual([item["name"] for item in manifest["packages"]], ["fastfetch"])
            installs = [call.args[0] for call in run.call_args_list if call.args[0][1:2] == ["install"]]
            self.assertEqual(installs, [
                ["brew", "install", "--build-from-source", "--no-ask", "homebrew/core/llvm"],
                ["brew", "install", "--build-bottle", "--no-ask", "homebrew/core/fastfetch"],
            ])
            self.assertEqual(sum(call.args[0][1:2] == ["bottle"] for call in run.call_args_list), 1)
            setup = next(call for call in run.call_args_list if "install-bundler-gems" in call.args[0])
            first_install = next(call for call in run.call_args_list if call.args[0][1:2] == ["install"])
            self.assertLess(run.call_args_list.index(setup), run.call_args_list.index(first_install))
            self.assertEqual(setup.args[0], ["bash", str(ROOT / "scripts/retry-fetch.sh"), "brew", "install-bundler-gems", "--add-groups=bottle"])
            self.assertEqual(setup.kwargs["env"]["BUNDLE_RETRY"], "3")
            self.assertEqual(setup.kwargs["env"]["BUNDLE_TIMEOUT"], "30")
            # The bottle work directory is freed once the bottle is in the output.
            work = next(Path(d).glob("intelbrew-build-*"))
            self.assertFalse((work / "fastfetch").exists())
            self.assertTrue((out / manifest["packages"][0]["filename"]).is_file())

    def test_free_scratch_removes_only_paths_inside_the_work_directory(self):
        from intelbrew.ci import _free_scratch
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); work = base / "work"; outside = base / "outside"
            for folder in (work / "tool-cache/go/pkg/mod/readonly", work / "tool", outside / "keep"):
                folder.mkdir(parents=True)
            locked = work / "tool-cache/go/pkg/mod/readonly"
            (locked / "module.go").write_text("package x\n")
            os.chmod(locked / "module.go", 0o444); os.chmod(locked, 0o555)
            (work / "tool/bottle.tar.gz").write_bytes(b"bottle")
            (work / "single").write_text("file")
            (outside / "keep/data").write_text("keep")
            (work / "link").symlink_to(outside / "keep")
            try:
                _free_scratch(work, work / "tool-cache", work / "tool", work / "single", work / "missing",
                              work / "link", outside / "keep", base, work)
                self.assertEqual(sorted(path.name for path in work.iterdir()), ["link"])
                self.assertEqual((outside / "keep/data").read_text(), "keep")
            finally:
                if locked.exists():
                    os.chmod(locked, 0o755)

    def test_free_scratch_never_raises(self):
        from intelbrew.ci import _free_scratch
        with tempfile.TemporaryDirectory() as d:
            work = Path(d) / "work"; target = work / "tool-cache"; target.mkdir(parents=True)
            with patch("intelbrew.ci.shutil.rmtree", side_effect=RuntimeError("boom")):
                _free_scratch(work, target)
            self.assertTrue(target.exists())

    def test_verify_does_not_install_transient_llvm(self):
        metadata = {'llvm': meta('llvm'), 'fastfetch': meta('fastfetch', build=['llvm'])}
        plan = Planner(lambda names: {name: metadata[name] for name in names}, {}, build=True).make(['fastfetch'])
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
        }
        manifest = {"root": "fastfetch", "core_commit": env["INTELBREW_CORE_COMMIT"],
                    "workflow_commit": env["GITHUB_SHA"], "packages": [record(name="fastfetch")],
                    "plan": plan, "verified": False}
        def fake_native(request, **kwargs):
            if request["mode"] == "inspect": return {name: metadata[name] for name in request["names"]}
            if request["mode"] == "receipt": return {"tap": "homebrew/core", "poured_from_bottle": True}
            return {}
        def fake_install(name, *args, **kwargs):
            if name == "llvm": raise AssertionError("transient LLVM must not be installed during verification")
        # Candidate archive validation has dedicated coverage; this isolates the native install boundary.
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, env, clear=True), \
             patch("intelbrew.ci.validate_candidate", return_value=manifest), \
             patch("intelbrew.ci.registry", return_value={}), patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.install_binary", side_effect=fake_install) as install, \
             patch("intelbrew.ci.run") as run, patch("intelbrew.ci.shutil.copyfile"), patch("intelbrew.ci.write_json_new"):
            verify("fastfetch", Path(d) / "candidate", Path(d) / "verified")
            self.assertEqual([call.args[0] for call in install.call_args_list], ["fastfetch"])
            self.assertEqual([call.args[0][1] for call in run.call_args_list if call.args[0][0] == "brew"], ["linkage", "test"])

    def test_verify_bootstraps_formula_test_gems_before_formula_tests(self):
        metadata = {'fastfetch': meta('fastfetch')}
        plan = Planner(lambda names: {name: metadata[name] for name in names}, {}, build=True).make(['fastfetch'])
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
        }
        manifest = {"root": "fastfetch", "core_commit": env["INTELBREW_CORE_COMMIT"],
                    "workflow_commit": env["GITHUB_SHA"], "packages": [record(name="fastfetch")],
                    "plan": plan, "verified": False}
        def fake_native(request, **kwargs):
            if request["mode"] == "inspect": return {name: metadata[name] for name in request["names"]}
            if request["mode"] == "receipt": return {"tap": "homebrew/core", "poured_from_bottle": True}
            return {}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, env, clear=True), \
             patch("intelbrew.ci.validate_candidate", return_value=manifest), \
             patch("intelbrew.ci.registry", return_value={}), patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.install_binary"), \
             patch("intelbrew.ci.run") as run, patch("intelbrew.ci.shutil.copyfile"), patch("intelbrew.ci.write_json_new"):
            verify("fastfetch", Path(d) / "candidate", Path(d) / "verified")
            setup = next(call for call in run.call_args_list if "install-bundler-gems" in call.args[0])
            first_test = next(call for call in run.call_args_list if call.args[0][1:2] == ["test"])
            self.assertLess(run.call_args_list.index(setup), run.call_args_list.index(first_test))
            self.assertEqual(setup.args[0], ["bash", str(ROOT / "scripts/retry-fetch.sh"), "brew", "install-bundler-gems", "--add-groups=formula_test"])
            self.assertEqual(setup.kwargs["env"]["BUNDLE_RETRY"], "3")
            self.assertEqual(setup.kwargs["env"]["BUNDLE_TIMEOUT"], "30")
            linkage = next(call for call in run.call_args_list if call.args[0][1:2] == ["linkage"])
            self.assertEqual(first_test.kwargs["env"]["HOMEBREW_GITHUB_ACTIONS"], "1")
            self.assertEqual(first_test.kwargs["env"]["HOMEBREW_TEST_TIMEOUT_SECS"], "1200")
            self.assertNotIn("GITHUB_ACTIONS_HOMEBREW_SELF_HOSTED", first_test.kwargs["env"])
            self.assertNotIn("HOMEBREW_GITHUB_ACTIONS", linkage.kwargs["env"])

    def test_verify_skips_tooling_bootstrap_for_empty_packages(self):
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
        }
        manifest = {"root": "fastfetch", "core_commit": env["INTELBREW_CORE_COMMIT"],
                    "workflow_commit": env["GITHUB_SHA"], "packages": [],
                    "plan": {"order": [], "nodes": {}}, "verified": False}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, env, clear=True), \
             patch("intelbrew.ci.validate_candidate", return_value=manifest), \
             patch("intelbrew.ci.run") as run, patch("intelbrew.ci.write_json_new"):
            verify("fastfetch", Path(d) / "candidate", Path(d) / "verified")
            self.assertFalse(any("install-bundler-gems" in call.args[0] for call in run.call_args_list))

    def test_build_prepares_sources_in_order_after_dependencies_are_installed(self):
        events = []
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "123", "RUNNER_TEMP": "",
        }
        metadata = {
            "subversion": meta("subversion", official=True),
            "netpbm": meta("netpbm", build=["subversion"], vcs_source=True, pinned_svn_source=True, license="GPL-3.0-or-later"),
        }
        def fake_native(request, **kwargs):
            if request.get("mode") == "inspect":
                return {name: metadata[name] for name in request["names"]}
            return {}
        def fake_read_json(path):
            if Path(path) == ROOT / "policy/targets.json": return {"formulae": ["netpbm"]}
            return json.loads(Path(path).read_text())
        def fake_install(name, meta, **kwargs):
            events.append(("install", name))
        def fake_prepare(names, work, **_kwargs):
            for name in names:
                events.append(("prepare_sources", name))
            return ({name: Path(work) / f"{name}-cache" for name in names}, {name: {} for name in names})
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {**env, "RUNNER_TEMP": d}, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={}), \
             patch("intelbrew.ci.read_json", side_effect=fake_read_json), \
             patch("intelbrew.ci.install_binary", side_effect=fake_install), \
             patch("intelbrew.ci._prepare_source_sets", side_effect=fake_prepare), \
             patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.run"):
            from intelbrew.ci import build
            try:
                build("netpbm", Path(d) / "candidate")
            except Exception:
                pass
            self.assertEqual(events, [("install", "subversion"), ("prepare_sources", "netpbm")])

    def test_build_installs_subversion_when_formula_has_pinned_svn_source(self):
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "123", "RUNNER_TEMP": "",
        }
        metadata = {
            "netpbm": meta("netpbm", vcs_source=True, pinned_svn_source=True, license="GPL-3.0-or-later"),
        }
        def fake_read_json(path):
            if Path(path) == ROOT / "policy/targets.json": return {"formulae": ["netpbm"]}
            return json.loads(Path(path).read_text())
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {**env, "RUNNER_TEMP": d}, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={}), \
             patch("intelbrew.ci.read_json", side_effect=fake_read_json), \
             patch("intelbrew.ci.shutil.which", return_value=None), \
             patch("intelbrew.ci._prepare_source_sets", return_value=({"netpbm": Path(d)}, {"netpbm": {}})), \
             patch("intelbrew.ci.native", return_value=metadata), \
             patch("intelbrew.ci.run") as run:
            from intelbrew.ci import build
            try:
                build("netpbm", Path(d) / "candidate")
            except Exception:
                pass
            svn_install = [call for call in run.call_args_list if "homebrew/core/subversion" in call.args[0]]
            self.assertEqual(len(svn_install), 1)
            self.assertEqual(svn_install[0].args[0], ["bash", str(ROOT / "scripts/retry-fetch.sh"), "brew", "install", "--force-bottle", "--no-ask", "homebrew/core/subversion"])

    def test_build_skips_subversion_bootstrap_when_plan_installs_it(self):
        env = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "X64", "INTELBREW_CORE_COMMIT": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "123", "RUNNER_TEMP": "",
        }
        metadata = {
            "subversion": meta("subversion", official=True),
            "netpbm": meta("netpbm", build=["subversion"], vcs_source=True, pinned_svn_source=True, license="GPL-3.0-or-later"),
        }
        def fake_native(request, **kwargs):
            if request.get("mode") == "inspect":
                return {name: metadata[name] for name in request["names"]}
            return {}
        def fake_read_json(path):
            if Path(path) == ROOT / "policy/targets.json": return {"formulae": ["netpbm"]}
            return json.loads(Path(path).read_text())
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {**env, "RUNNER_TEMP": d}, clear=True), \
             patch("intelbrew.ci.sync_registry", return_value="c" * 40), \
             patch("intelbrew.ci.registry", return_value={}), \
             patch("intelbrew.ci.read_json", side_effect=fake_read_json), \
             patch("intelbrew.ci.shutil.which", return_value=None), \
             patch("intelbrew.ci._prepare_source_sets", return_value=({"netpbm": Path(d)}, {"netpbm": {}})), \
             patch("intelbrew.ci.native", side_effect=fake_native), \
             patch("intelbrew.ci.install_binary"), \
             patch("intelbrew.ci.run") as run:
            from intelbrew.ci import build
            try:
                build("netpbm", Path(d) / "candidate")
            except Exception:
                pass
            svn_bootstrap = [call for call in run.call_args_list if "homebrew/core/subversion" in call.args[0]]
            self.assertEqual(svn_bootstrap, [])

    def test_version_matches_changelog(self):
        from intelbrew import __version__
        changelog = (ROOT / "CHANGELOG.md").read_text()
        self.assertRegex(changelog, rf"(?m)^## {re.escape(__version__)} ")

    def test_readme_greater_than_does_not_become_blockquote(self):
        quote = re.compile(r"^ {0,3}>")
        offenders = []
        for name in ("README.md", "README.pl.md"):
            for number, line in enumerate((ROOT / name).read_text().splitlines(), 1):
                if quote.match(line):
                    offenders.append(f"{name}:{number}")
        self.assertEqual(offenders, [])

    def test_readme_documents_pinned_git_and_subversion_sources(self):
        english = (ROOT / "README.md").read_text()
        polish = (ROOT / "README.pl.md").read_text()
        self.assertRegex(english, r"Git sources pinned to a\s+full commit")
        self.assertRegex(english, r"Subversion sources pinned to an exact revision")
        self.assertRegex(polish, r"Źródła Git przypięte do pełnego commita")
        self.assertRegex(polish, r"źródła Subversion przypięte do dokładnej rewizji")

    def test_readme_qt6_module_count_matches_registry(self):
        blocked = set(load_config()["blocked_source_builds"])
        modules = sorted(path.stem for path in (ROOT / "registry").glob("qt*.json")
                         if path.stem not in blocked and "@" not in path.stem)
        self.assertGreater(len(modules), 0)
        count = str(len(modules))
        self.assertRegex((ROOT / "README.md").read_text(),
                         rf"All {count} modular Qt6 module formulas")
        self.assertRegex((ROOT / "README.pl.md").read_text(),
                         rf"Wszystkie {count} modułowych")

    def test_readme_records_retired_source_holds(self):
        english = re.sub(r"\s+", " ", (ROOT / "README.md").read_text())
        polish = re.sub(r"\s+", " ", (ROOT / "README.pl.md").read_text())
        retired = "77fb639065c7f11b3c9c781a38013c2172f6c1fc3e5fe58efc1af975b6f861c5"
        self.assertRegex(english, r"`openjdk` 27 \(upstream now requires Arm on macOS\) and `epubcheck` through it, are blocked by the planner")
        self.assertRegex(english, r"`source_build_holds` still lists the earlier `openjdk` 27\.0\.1\.1 formula file")
        self.assertRegex(english, r"`hashcat` 8\.0\.0 formula file")
        self.assertRegex(english, r"`qtbase` 6\.12\.0_1")
        self.assertRegex(english, r"`ocrmypdf` 17\.13\.0")
        self.assertNotIn(retired, english)
        self.assertRegex(polish, r"`epubcheck`, są blokowane już na etapie planowania")
        self.assertRegex(polish, r"`source_build_holds` nadal zawiera wcześniejszy plik formuły `openjdk` 27\.0\.1\.1")
        self.assertRegex(polish, r"`hashcat` 8\.0\.0")
        self.assertRegex(polish, r"`qtbase` 6\.12\.0_1")
        self.assertRegex(polish, r"`ocrmypdf` 17\.13\.0")
        self.assertNotIn(retired, polish)
        holds = (ROOT / "docs/BUILD-HOLDS.md").read_text()
        self.assertIn("intel-39399228992-1-qtbase", holds)
        self.assertIn("intel-39377814000-1-ocrmypdf", holds)
        self.assertIn("removed from `source_build_holds`", holds)

    def test_readme_skips_roots_that_rebuild_a_runtime_toolchain_on_blocked_llvm(self):
        english = re.sub(r"\s+", " ", (ROOT / "README.md").read_text())
        polish = re.sub(r"\s+", " ", (ROOT / "README.pl.md").read_text())
        self.assertRegex(english, r"source-builds this LLVM and also source-builds a formula that needs it at runtime")
        self.assertRegex(polish, r"buduje to LLVM ze źródeł i jednocześnie buduje ze źródeł formułę, która potrzebuje go w czasie działania")

    def test_readme_marks_simdutf_as_an_example_formula(self):
        english = re.sub(r"\s+", " ", (ROOT / "README.md").read_text())
        polish = re.sub(r"\s+", " ", (ROOT / "README.pl.md").read_text())
        self.assertRegex(english, r"`simdutf` is only an example")
        self.assertRegex(polish, r"`simdutf` poniżej to tylko przykład")

    def test_target_list_includes_popular_intel_gap_formulae(self):
        targets = read_json(ROOT / "policy/targets.json")["formulae"]
        self.assertEqual(targets, sorted(set(targets)))
        self.assertTrue(all(canonical_name(name) == name for name in targets))
        expected = [
            "cloudflared", "docker", "docker-compose", "git-lfs", "glab", "helm",
            "just", "lazygit", "neovim", "pnpm", "rclone", "uv",
        ]
        self.assertEqual([name for name in expected if name not in targets], [])
