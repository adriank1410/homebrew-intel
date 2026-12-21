# SPDX-License-Identifier: BSD-2-Clause
import copy, hashlib, io, os, random, socket, tempfile, unittest, urllib.error
from pathlib import Path
from unittest.mock import patch
from intelbrew.core import (Error, Planner, artifact_url, basename, brew_env, canonical_name,
                            download, ensure_complete, load_config, matching_record, read_json, require_sha,
                            validate_record, write_json_new, native)
from helpers import G,H,meta,record

class ValidationTests(unittest.TestCase):
    def test_native_can_use_an_isolated_build_cache_without_changing_process_env(self):
        with patch.dict(os.environ, {"HOMEBREW_CACHE": "/original-cache"}), patch('intelbrew.core.run', return_value='{}') as call:
            native({"mode":"build-context"}, ci=True, cache=Path('/isolated-cache'))
            self.assertEqual(call.call_args.kwargs['env']['HOMEBREW_CACHE'], '/isolated-cache')
            self.assertEqual(os.environ['HOMEBREW_CACHE'], '/original-cache')
    def test_canonical_names(self):
        for n in ['openssl@3','c++','python@3.14','foo-bar','gtk+3']:self.assertEqual(canonical_name('homebrew/core/'+n),n)
    def test_name_injection_rejected(self):
        for n in ['../foo','evil/tap/foo','--help','foo;id','foo\nbar','a..b','','A','foo@x']:
            with self.subTest(n=n),self.assertRaises(Error):canonical_name(n)
    def test_basename_rejects_paths(self):
        for n in ['../foo','/tmp/a','foo/bar','-bad\n','a\\b','.',None]:
            with self.subTest(n=n),self.assertRaises(Error):basename(n)
    def test_sha_lengths(self):
        self.assertEqual(require_sha(H),H);self.assertEqual(require_sha(G,git=True),G)
        for bad in [None,'a'*63,'g'*64,123]:
            with self.assertRaises(Error):require_sha(bad)
    def test_valid_record(self):self.assertEqual(validate_record(record())['name'],'tool')
    def test_exact_record_schema(self):
        r=record();r['unknown']=True
        with self.assertRaises(Error):validate_record(r)
    def test_wrong_target_rejected(self):
        for f,v in [('arch','arm64'),('tag','tahoe'),('cellar','/opt/homebrew/Cellar')]:
            with self.assertRaises(Error):validate_record(record(**{f:v}))
    def test_revision_consistency(self):
        with self.assertRaises(Error):validate_record(record(revision=1))
        validate_record(record(revision=1,pkg_version='1.0_1',filename='tool--1.0_1.sequoia.bottle.tar.gz'))
    def test_published_release_required(self):
        with self.assertRaises(Error):validate_record(record(release=None))
        validate_record(record(release=None),published=False)
    def test_matching_record(self):
        self.assertIsNotNone(matching_record(meta(),{'tool':record()}));self.assertIsNone(matching_record(meta(formula_sha256='c'*64),{'tool':record()}))
    def test_artifact_url_identity(self):
        self.assertIn('/releases/download/',artifact_url('adriank1410/homebrew-intel',record()))
        with self.assertRaises(Error):artifact_url('evil/repo',record())
    def test_safe_new_json(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'x';write_json_new(p,{'a':1})
            with self.assertRaises(FileExistsError):write_json_new(p,{'a':2})
            self.assertEqual(read_json(p),{'a':1})
    def test_json_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'x';write_json_new(p,{});q=Path(d)/'q';q.symlink_to(p)
            with self.assertRaises(Error):read_json(q)
    def test_bad_cache_retained(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'b';p.write_bytes(b'keep me')
            with self.assertRaises(Error):download('https://github.com/a/b',p,H,7)
            self.assertEqual(p.read_bytes(),b'keep me')
    def test_external_download_rejected(self):
        for u in ['http://github.com/a','https://evil.test/a','https://u:p@github.com/a']:
            with self.assertRaises(Error):download(u,Path('/unused'),H,100)

    def test_download_retries_read_timeout_and_rechecks_digest(self):
        payload = b'retryable bottle payload'
        expected = hashlib.sha256(payload).hexdigest()

        class Response:
            def __init__(self): self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return {}
            def read(self, size):
                self.reads += 1
                return payload if self.reads == 1 else b''

        class Opener:
            def __init__(self): self.calls = 0
            def open(self, url, timeout):
                self.calls += 1
                if self.calls == 1: raise socket.timeout('The read operation timed out')
                return Response()

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            sleep.assert_called_once_with(1)

    def test_download_retries_transient_dns_failure_and_rechecks_digest(self):
        payload = b'retryable dns payload'
        expected = hashlib.sha256(payload).hexdigest()

        class Response:
            def __init__(self): self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return {}
            def read(self, size):
                self.reads += 1
                return payload if self.reads == 1 else b''

        class Opener:
            def __init__(self): self.calls = 0
            def open(self, url, timeout):
                self.calls += 1
                if self.calls == 1:
                    raise urllib.error.URLError(socket.gaierror(-2, 'Name or service not known'))
                return Response()

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            sleep.assert_called_once_with(1)

    def test_download_retries_transient_http_server_error_and_rechecks_digest(self):
        payload = b'retryable http 500 payload'
        expected = hashlib.sha256(payload).hexdigest()

        class Response:
            def __init__(self): self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return {}
            def read(self, size):
                self.reads += 1
                return payload if self.reads == 1 else b''

        class Opener:
            def __init__(self): self.calls = 0
            def open(self, url, timeout):
                self.calls += 1
                if self.calls == 1:
                    raise urllib.error.HTTPError(url, 500, 'Internal Server Error', {}, io.BytesIO(b''))
                return Response()

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            sleep.assert_called_once_with(1)

    def test_download_retries_incomplete_read_and_rechecks_digest(self):
        import http.client
        payload = b'retryable incomplete payload'
        expected = hashlib.sha256(payload).hexdigest()

        class Response:
            def __init__(self, fail=False):
                self.fail = fail
                self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return {}
            def read(self, size):
                if self.fail:
                    raise http.client.IncompleteRead(b'partial')
                self.reads += 1
                return payload if self.reads == 1 else b''

        class Opener:
            def __init__(self): self.calls = 0
            def open(self, url, timeout):
                self.calls += 1
                return Response(fail=self.calls == 1)

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "1"}), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            sleep.assert_called_once_with(1)

    def test_download_retries_repeated_http_504_with_download_backoff(self):
        payload = b'retryable http 504 payload'
        expected = hashlib.sha256(payload).hexdigest()

        class Response:
            def __init__(self): self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return {}
            def read(self, size):
                self.reads += 1
                return payload if self.reads == 1 else b''

        class Opener:
            def __init__(self): self.calls = 0
            def open(self, url, timeout):
                self.calls += 1
                if self.calls < 5:
                    raise urllib.error.HTTPError(url, 504, 'Gateway Time-out', {}, io.BytesIO(b''))
                return Response()

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {
                 "INTELBREW_DOWNLOAD_RETRY_ATTEMPTS": "6",
                 "INTELBREW_DOWNLOAD_RETRY_DELAY": "1",
             }, clear=False), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 5)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8])

    def test_download_resumes_from_partial_after_incomplete_read(self):
        import http.client
        payload = b'resumable bottle payload bytes'
        expected = hashlib.sha256(payload).hexdigest()
        split = 10

        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)

        class Response:
            def __init__(self, body, status=200, headers=None):
                self.body = body
                self.status = status
                self._headers = Headers(headers or {})
                self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return self.status
            @property
            def headers(self): return self._headers
            def read(self, size):
                if self.status == 200 and self.reads == 0 and len(self.body) < len(payload):
                    self.reads += 1
                    data = self.body
                    # Simulate a truncated stream that already flushed some bytes.
                    raise http.client.IncompleteRead(data)
                self.reads += 1
                if self.reads == 1:
                    return self.body
                return b''

        class Opener:
            def __init__(self):
                self.calls = 0
                self.requests = []
            def open(self, request, timeout):
                self.calls += 1
                self.requests.append(request)
                if self.calls == 1:
                    # Write the prefix through the real download path by returning
                    # a response whose first read raises IncompleteRead after the
                    # caller already persisted earlier chunks. Emulate by writing
                    # prefix ourselves is awkward; instead return a response that
                    # yields the prefix once then raises on the next read.
                    class First:
                        def __init__(self):
                            self.stage = 0
                            self._headers = Headers()
                        def __enter__(self): return self
                        def __exit__(self, *args): return False
                        def getcode(self): return 200
                        @property
                        def headers(self): return self._headers
                        def read(self, size):
                            self.stage += 1
                            if self.stage == 1:
                                return payload[:split]
                            raise http.client.IncompleteRead(payload[:split])
                    return First()
                range_header = request.get_header('Range')
                self.last_range = range_header
                if range_header != f'bytes={split}-':
                    raise AssertionError(f'unexpected Range: {range_header!r}')
                return Response(
                    payload[split:],
                    status=206,
                    headers={'Content-Range': f'bytes {split}-{len(payload)-1}/{len(payload)}'},
                )

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {
                 "INTELBREW_DOWNLOAD_RETRY_ATTEMPTS": "3",
                 "INTELBREW_DOWNLOAD_RETRY_DELAY": "1",
             }, clear=False), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            sleep.assert_called_once_with(1)

    def test_download_reuses_complete_partial_after_incomplete_read_at_eof(self):
        import http.client
        import io
        payload = b'complete bottle payload bytes for eof test'
        expected = hashlib.sha256(payload).hexdigest()

        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)

        class Opener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout):
                self.calls += 1
                if self.calls == 1:
                    class First:
                        def __init__(self):
                            self.stage = 0
                            self._headers = Headers()
                        def __enter__(self): return self
                        def __exit__(self, *args): return False
                        def getcode(self): return 200
                        @property
                        def headers(self): return self._headers
                        def read(self, size):
                            self.stage += 1
                            if self.stage == 1:
                                return payload
                            raise http.client.IncompleteRead(payload)
                    return First()
                # If a second request is made, simulate server rejecting invalid Range with 416
                raise urllib.error.HTTPError(request.full_url, 416, 'Range Not Satisfiable', {}, io.BytesIO(b''))

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {
                 "INTELBREW_DOWNLOAD_RETRY_ATTEMPTS": "3",
                 "INTELBREW_DOWNLOAD_RETRY_DELAY": "1",
             }, clear=False), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            # The second attempt should accept the already complete and valid partial
            # without making another HTTP request that would fail with 416.
            self.assertEqual(opener.calls, 1)
            sleep.assert_called_once_with(1)

    def test_download_restarts_if_full_size_partial_has_corrupt_checksum(self):
        import http.client
        payload = b'valid bottle payload content'
        expected = hashlib.sha256(payload).hexdigest()

        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)

        class Response:
            def __init__(self, body):
                self.body = body
                self.reads = 0
                self._headers = Headers()
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def getcode(self): return 200
            @property
            def headers(self): return self._headers
            def read(self, size):
                self.reads += 1
                return self.body if self.reads == 1 else b''

        class Opener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout):
                self.calls += 1
                if self.calls == 1:
                    class CorruptFirst:
                        def __init__(self):
                            self.stage = 0
                            self._headers = Headers()
                        def __enter__(self): return self
                        def __exit__(self, *args): return False
                        def getcode(self): return 200
                        @property
                        def headers(self): return self._headers
                        def read(self, size):
                            self.stage += 1
                            if self.stage == 1:
                                return b'x' * len(payload)
                            raise http.client.IncompleteRead(b'x' * len(payload))
                    return CorruptFirst()
                # Second call should download from scratch (no Range header)
                self.last_range = request.get_header('Range')
                return Response(payload)

        opener = Opener()
        with tempfile.TemporaryDirectory() as d, \
             patch('intelbrew.core.urllib.request.build_opener', return_value=opener), \
             patch.dict(os.environ, {
                 "INTELBREW_DOWNLOAD_RETRY_ATTEMPTS": "3",
                 "INTELBREW_DOWNLOAD_RETRY_DELAY": "1",
             }, clear=False), \
             patch('intelbrew.core.time.sleep') as sleep:
            target = Path(d) / 'artifact'
            download('https://github.com/a/b', target, expected, len(payload))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.calls, 2)
            self.assertIsNone(opener.last_range)
            sleep.assert_called_once_with(1)

    def test_is_transient_error_identifies_network_and_server_errors(self):
        from intelbrew.core import is_transient_error
        import io
        import socket
        import urllib.error
        self.assertTrue(is_transient_error(TimeoutError("timed out")))
        self.assertTrue(is_transient_error(socket.timeout("timed out")))
        self.assertTrue(is_transient_error(ConnectionResetError("connection reset")))
        with urllib.error.HTTPError("url", 502, "Bad Gateway", {}, io.BytesIO(b"")) as err:
            self.assertTrue(is_transient_error(err))
        with urllib.error.HTTPError("url", 429, "Too Many Requests", {}, io.BytesIO(b"")) as err:
            self.assertTrue(is_transient_error(err))
        self.assertTrue(is_transient_error(Error("gh failed (1): HTTP 500: Error creating asset temp dir")))
        self.assertTrue(is_transient_error(Error("gh failed (1): HTTP 503: Service Unavailable")))
        self.assertTrue(is_transient_error(Error("fatal: the remote end hung up unexpectedly")))
        self.assertTrue(is_transient_error(Error("error: RPC failed; HTTP 500 curl 22")))
        self.assertTrue(is_transient_error(Error("gh failed (1): public good verifier is not available")))
        self.assertTrue(is_transient_error(Error(
            "gh failed (1): error creating Sigstore verifier: no valid Sigstore verifiers could be initialized")))
        self.assertTrue(is_transient_error(Error(
            "gh failed (1): pull request create failed: GraphQL: Something went wrong while executing your "
            "query on 2026-12-16T18:03:59Z. Please include `1BC1:1D09BA` when reporting this issue.")))

    def test_is_transient_error_treats_incomplete_read_as_transient(self):
        import http.client
        from intelbrew.core import is_transient_error
        self.assertTrue(is_transient_error(http.client.IncompleteRead(b"partial")))
        self.assertTrue(is_transient_error(Error("IncompleteRead(123 bytes read)")))

    def test_retry_recovers_git_connection_failure_from_real_subprocess(self):
        from intelbrew.core import retry_transient, run
        import sys
        with tempfile.TemporaryDirectory() as directory:
            count = Path(directory) / "attempts"
            script = (
                "import pathlib, sys; p=pathlib.Path(sys.argv[1]); "
                "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); "
                "sys.stderr.write(\"fatal: unable to access 'https://github.com/adriank1410/homebrew-intel/': "
                "Failed to connect to github.com port 443 after 75005 ms: Couldn't connect to server\"); "
                "sys.exit(128 if n == 1 else 0)"
            )
            with patch.dict(os.environ, {"INTELBREW_RETRY_DELAY": "0", "INTELBREW_RETRY_ATTEMPTS": "3"}):
                retry_transient(lambda: run([sys.executable, "-c", script, str(count)]))
            self.assertEqual(count.read_text(), "2")

    def test_echoed_command_retains_stdout_diagnostics_for_retry(self):
        from contextlib import redirect_stdout, redirect_stderr
        from intelbrew.core import is_transient_error, run
        import sys
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), self.assertRaises(Error) as failure:
            run([sys.executable, '-c',
                 'import sys; print("go mod download: lookup proxy.golang.org: i/o timeout"); '
                 'print("Unsupported platform", file=sys.stderr); sys.exit(1)'], echo=True)
        self.assertTrue(is_transient_error(failure.exception))
        self.assertIn('proxy.golang.org', output.getvalue())
        self.assertIn('Unsupported platform', errors.getvalue())

    def test_is_transient_error_does_not_treat_sha_digits_as_http_status(self):
        from intelbrew.core import is_transient_error
        self.assertTrue(is_transient_error(Error(
            "gh failed (1): GET https://api.github.com/repos/x/y/commits/abc404def timed out")))
        self.assertTrue(is_transient_error(Error("RPC failed; HTTP 500 after object 401aaa")))
        self.assertFalse(is_transient_error(Error("gh failed (1): gh: Not Found (HTTP 404)")))

    def test_is_transient_error_retries_cloudflare_522_not_bare_digits_or_curl_56(self):
        import io
        import urllib.error
        from intelbrew.core import is_transient_error
        self.assertTrue(is_transient_error(Error(
            "curl: (56) The requested URL returned error: 522")))
        self.assertTrue(is_transient_error(Error("brew failed (1): HTTP 522")))
        with urllib.error.HTTPError("url", 522, "", {}, io.BytesIO(b"")) as err:
            self.assertTrue(is_transient_error(err))
        self.assertFalse(is_transient_error(Error(
            "resource sha256 522e7b4c9a1d0f6e8c3b7a5d4e2f1c0b9a8d7e6f5c4b3a2918071625344")))
        self.assertFalse(is_transient_error(Error(
            "curl: (56) Failure writing output to destination")))

    def test_is_transient_error_retries_expired_signed_url_618(self):
        import io
        import urllib.error
        from intelbrew.core import is_transient_error
        with urllib.error.HTTPError("url", 618, "jwt:expired", {}, io.BytesIO(b"")) as err:
            self.assertTrue(is_transient_error(err))
            self.assertTrue(is_transient_error(Error(f"Download failed; partial retained at x.partial: {err}")))
        self.assertFalse(is_transient_error(Error(
            "resource sha256 618e7b4c9a1d0f6e8c3b7a5d4e2f1c0b9a8d7e6f5c4b3a2918071625344")))

    def test_is_transient_error_rejects_permanent_and_integrity_errors(self):
        from intelbrew.core import is_transient_error
        import io
        import urllib.error
        with urllib.error.HTTPError("url", 404, "Not Found", {}, io.BytesIO(b"")) as err:
            self.assertFalse(is_transient_error(err))
        with urllib.error.HTTPError("url", 401, "Unauthorized", {}, io.BytesIO(b"")) as err:
            self.assertFalse(is_transient_error(err))
        self.assertFalse(is_transient_error(Error("gh failed (1): gh: Not Found (HTTP 404)")))
        self.assertFalse(is_transient_error(Error("gh failed (1): signature verification failed")))
        self.assertFalse(is_transient_error(Error("Checksum/size mismatch; retained at ...")))
        self.assertFalse(is_transient_error(ValueError("Invalid JSON")))

    def test_run_with_timeout_raises_transient_error(self):
        from intelbrew.core import is_transient_error, run
        with self.assertRaises(Error) as exc:
            run(["sleep", "1"], timeout=0.01)
        self.assertIn("timed out after 0.01s", str(exc.exception))
        self.assertTrue(is_transient_error(exc.exception))

    def test_env_strips_tokens(self):
        with patch.dict(os.environ,{'GH_TOKEN':'x','GITHUB_TOKEN':'x','RUBYOPT':'bad','HOMEBREW_CORE_GIT_REMOTE':'unchanged'}):
            e=brew_env();self.assertNotIn('GH_TOKEN',e);self.assertNotIn('RUBYOPT',e);self.assertEqual(e['HOMEBREW_CORE_GIT_REMOTE'],'unchanged')

    def test_brew_env_ci_sets_bundler_retry(self):
        e = brew_env(ci=True)
        self.assertEqual(e['BUNDLE_RETRY'], '3')
        self.assertEqual(e['BUNDLE_TIMEOUT'], '30')
        self.assertEqual(e['HOMEBREW_NO_INSTALL_FROM_API'], '1')
        local_e = brew_env(ci=False)
        self.assertNotIn('BUNDLE_RETRY', local_e)
        self.assertNotIn('BUNDLE_TIMEOUT', local_e)

class PlannerTests(unittest.TestCase):
    def plan(self,nodes,roots=('tool',),records=None,**kwargs):return Planner(lambda names:{n:copy.deepcopy(nodes[n]) for n in names},records or {},**kwargs).make(roots)
    def test_official_older_bottle(self):self.assertEqual(self.plan({'tool':meta(official=True)})['nodes']['tool']['provider'],'official')
    def test_installed_current(self):self.assertEqual(self.plan({'tool':meta(installed=True)})['nodes']['tool']['provider'],'installed')
    def test_missing_no_compile(self):
        p=self.plan({'tool':meta()});self.assertEqual(p['nodes']['tool']['provider'],'missing')
        with self.assertRaises(Error):ensure_complete(p)
    def test_personal_match(self):self.assertEqual(self.plan({'tool':meta()},records={'tool':record()})['nodes']['tool']['provider'],'personal')
    def test_build_edges_only_for_source(self):
        p=self.plan({'tool':meta(official=True,build=['x'],test=['y'])});self.assertEqual(p['order'],['tool'])
        p=self.plan({'tool':meta(build=['x']),'x':meta('x',official=True)},build=True);self.assertEqual(p['order'],['x','tool'])
    def test_runtime_dependency_order(self):
        p=self.plan({'tool':meta(runtime=['dep'],official=True),'dep':meta('dep',official=True)});self.assertEqual(p['order'],['dep','tool'])
    def test_pinned_upgrade_blocked(self):
        with self.assertRaises(Error):self.plan({'tool':meta(pinned=True)})
    def test_foreign_options_head_newer_disabled_blocked(self):
        for f,v in [('foreign_install',True),('installed_options',['--x']),('installed_head',True),('installed_newer',True),('disabled',True)]:
            with self.subTest(f=f),self.assertRaises(Error):self.plan({'tool':meta(**{f:v})})
    def test_cycle_detected(self):
        with self.assertRaisesRegex(Error,'cycle'):self.plan({'tool':meta(runtime=['dep'],official=True),'dep':meta('dep',runtime=['tool'],official=True)})
    def test_graph_budget(self):
        with self.assertRaisesRegex(Error,'exceeds'):self.plan({'tool':meta(runtime=['dep'],official=True),'dep':meta('dep',official=True)},max_nodes=1)
    def test_blocked_heavy(self):
        with self.assertRaisesRegex(Error,'excluded'):self.plan({'tool':meta()},build=True,blocked=['tool'])
    def test_blocked_source_builds_policy_blocks_qtwebengine_stack(self):
        cfg = load_config()
        self.assertIn('qtwebengine', cfg['blocked_source_builds'])
        self.assertIn('qt', cfg['blocked_source_builds'])
        self.assertIn('qtwebview', cfg['blocked_source_builds'])
        for name in ('qtwebengine', 'qt', 'qtwebview'):
            with self.subTest(name=name), self.assertRaisesRegex(Error, f'Source build excluded by policy: {name}'):
                self.plan({name: meta(name)}, roots=[name], build=True, blocked=cfg['blocked_source_builds'])
    def test_vcs_source_build_is_rejected_before_dependencies_are_inspected(self):
        calls=[]
        def inspect(names):
            calls.append(list(names))
            return {name: copy.deepcopy({'tool':meta('tool',build=['dep'],vcs_source=True),
                                         'dep':meta('dep')}[name]) for name in names}
        with self.assertRaisesRegex(Error,'VCS source needs review: tool'):
            Planner(inspect,{},build=True).make(['tool'])
        self.assertEqual(calls,[['tool']])
    def test_vcs_source_metadata_does_not_block_binary_providers(self):
        official=self.plan({'tool':meta(official=True,vcs_source=True)},build=True)
        personal=self.plan({'tool':meta(vcs_source=True)},records={'tool':record()},build=True)
        self.assertEqual(official['nodes']['tool']['provider'],'official')
        self.assertEqual(personal['nodes']['tool']['provider'],'personal')
    def test_pinned_git_source_can_be_built(self):
        result=self.plan({'tool':meta(vcs_source=True,pinned_git_source=True)},build=True)
        self.assertEqual(result['nodes']['tool']['provider'],'build')
    def test_string_pinned_git_flag_cannot_enable_source_build(self):
        with self.assertRaisesRegex(Error,'VCS source needs review'):
            self.plan({'tool':meta(vcs_source=True,pinned_git_source='true')},build=True)
    def test_pinned_svn_source_can_be_built(self):
        result=self.plan({'tool':meta(vcs_source=True,pinned_svn_source=True)},build=True)
        self.assertEqual(result['nodes']['tool']['provider'],'build')
    def test_string_pinned_svn_flag_cannot_enable_source_build(self):
        with self.assertRaisesRegex(Error,'VCS source needs review'):
            self.plan({'tool':meta(vcs_source=True,pinned_svn_source='true')},build=True)
    def test_source_build_needing_another_architecture_is_blocked_before_scheduling(self):
        # openjdk 27 declares `depends_on arch: :arm64`; on Intel the build job
        # could only fail (run 49135636919, epubcheck through openjdk).
        nodes={'tool':meta(runtime=['jdk']),'jdk':meta('jdk',arch_unsupported=True)}
        with self.assertRaisesRegex(Error,r'Requires another CPU architecture \(depends_on arch\): jdk'):
            self.plan(nodes,build=True)
        with self.assertRaisesRegex(Error,'Requires another CPU architecture'):
            self.plan(nodes,roots=('jdk',),build=True)
    def test_architecture_block_applies_only_to_source_builds(self):
        nodes={'tool':meta(runtime=['jdk']),'jdk':meta('jdk',official=True,arch_unsupported=True)}
        self.assertEqual(self.plan(nodes,build=True)['nodes']['jdk']['provider'],'official')
        self.assertEqual(self.plan({'tool':meta(arch_unsupported=True)})['nodes']['tool']['provider'],'missing')
        with self.assertRaisesRegex(Error,'Invalid architecture metadata: tool'):
            self.plan({'tool':meta(arch_unsupported='true')},build=True)
        self.assertEqual(self.plan({'tool':meta()},build=True)['nodes']['tool']['provider'],'build')
    def test_alias_not_accepted(self):
        with self.assertRaises(Error):self.plan({'tool':meta('canonical')})
    def test_root_dedup(self):self.assertEqual(self.plan({'tool':meta(official=True)},roots=['tool','homebrew/core/tool'])['roots'],['tool'])
    def test_personal_runtime_drift(self):
        r=record(runtime_dependencies=[dict(name='dep',pkg_version='0.9',formula_sha256=H)])
        with self.assertRaisesRegex(Error,'drift'):self.plan({'tool':meta(runtime=['dep']),'dep':meta('dep',official=True)},records={'tool':r})
    def test_ci_replans_stale_personal(self):
        r=record(runtime_dependencies=[dict(name='dep',pkg_version='0.9',formula_sha256=H)])
        nodes={'tool':meta(runtime=['dep'],build=['cmake']),'dep':meta('dep',official=True),'cmake':meta('cmake',official=True)}
        p=self.plan(nodes,records={'tool':r},build=True);self.assertEqual(p['nodes']['tool']['provider'],'build');self.assertIn('cmake',p['order'])
    def test_random_dags_dependency_first(self):
        rng=random.Random(124718)
        for count in range(2,52):
            nodes={}
            for i in range(count):nodes[f'p{i}']=meta(f'p{i}',runtime=[f'p{j}' for j in range(i) if rng.random()<.3],official=True)
            p=self.plan(nodes,roots=list(nodes));pos={n:i for i,n in enumerate(p['order'])}
            for n,m in nodes.items():
                for dep in m['runtime']:self.assertLess(pos[dep],pos[n])
