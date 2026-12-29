# SPDX-License-Identifier: BSD-2-Clause
"""Pure planning, validation and transport. No Homebrew mutations happen here."""
from __future__ import annotations
import hashlib,http.client,json,os,re,socket,subprocess,sys,tarfile,time,urllib.error,urllib.parse,urllib.request
from pathlib import Path,PurePosixPath
ROOT=Path(__file__).resolve().parents[1];NAME=re.compile(r"[a-z0-9][a-z0-9+_.-]*(?:@[0-9][a-z0-9+_.-]*)?\Z");SHA256=re.compile(r"[0-9a-f]{64}\Z");SHA1=re.compile(r"[0-9a-f]{40}\Z");TAG=re.compile(r"intel-[0-9]+-[0-9]+-[a-z0-9_.+-]+\Z");MAX_JSON=8*1024*1024;MAX_ARTIFACT=2_000_000_000;MAX_OFFICIAL_METADATA=64*1024*1024
RECORD_KEYS={"schema","name","version","revision","version_scheme","pkg_version","formula_sha256","recipe_sha256","core_commit","brew_commit","tag","arch","cellar","filename","sha256","size","license","runtime_dependencies","source","release","workflow_commit","run_id"}
LLVM_NO_PGO = "llvm-no-pgo"
OPENJDK_INTEL_BOOT_JDK_26 = "openjdk-intel-boot-jdk-26"
# Owner-approved recipe variants: formula -> the only profile it may use.
APPROVED_BUILD_PROFILES = {"llvm": LLVM_NO_PGO, "openjdk": OPENJDK_INTEL_BOOT_JDK_26}
_TRANSIENT_NETWORK=(TimeoutError, socket.timeout, ConnectionError, socket.gaierror, http.client.IncompleteRead)
class Error(RuntimeError):pass

def retry_settings():
    try:
        attempts=int(os.environ.get("INTELBREW_RETRY_ATTEMPTS","3"))
        delay=float(os.environ.get("INTELBREW_RETRY_DELAY","0" if "unittest" in sys.modules else "5"))
    except (TypeError,ValueError) as exc:
        raise Error("Invalid INTELBREW_RETRY_ATTEMPTS or INTELBREW_RETRY_DELAY") from exc
    if attempts<1 or delay<0:raise Error("Invalid INTELBREW_RETRY_ATTEMPTS or INTELBREW_RETRY_DELAY")
    return attempts,delay

def download_retry_settings():
    """Stronger defaults for release-asset downloads (CDN 5xx / timeouts)."""
    try:
        attempts=int(os.environ.get("INTELBREW_DOWNLOAD_RETRY_ATTEMPTS","6"))
        delay=float(os.environ.get("INTELBREW_DOWNLOAD_RETRY_DELAY",
                     os.environ.get("INTELBREW_RETRY_DELAY","0" if "unittest" in sys.modules else "5")))
    except (TypeError,ValueError) as exc:
        raise Error("Invalid INTELBREW_DOWNLOAD_RETRY_ATTEMPTS or INTELBREW_DOWNLOAD_RETRY_DELAY") from exc
    if attempts<1 or delay<0:raise Error("Invalid INTELBREW_DOWNLOAD_RETRY_ATTEMPTS or INTELBREW_DOWNLOAD_RETRY_DELAY")
    return attempts,delay

def retry_transient(operation,settings=None):
    """Retry a network/CLI operation on classified transient failures."""
    attempts,delay=settings if settings is not None else retry_settings()
    for attempt in range(attempts):
        if attempt>0 and delay>0:time.sleep(delay*(2**(attempt-1)))
        try:return operation()
        except Exception as exc:
            if hasattr(exc,"close"):
                try:exc.close()
                except Exception:pass
            if not is_transient_error(exc) or attempt==attempts-1:raise
    raise Error("retry_transient exhausted without a result")

def is_transient_error(exc: Exception | str) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in {408, 429, 500, 502, 503, 504, 522, 618}
    if isinstance(exc, _TRANSIENT_NETWORK):
        return True
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, _TRANSIENT_NETWORK):
            return True
        return is_transient_error(str(exc.reason))
    msg = str(exc).lower()
    # Status codes must not be bare digit substrings: a SHA or URL path can
    # contain "404"/"401"/"403" inside an otherwise retryable timeout.
    non_transient = (
        "http 404", "not found", "http 401", "unauthorized", "http 403", "forbidden",
        "signature verification failed", "checksum/size mismatch",
        "sha-256 mismatch", "digest/size mismatch", "invalid json",
        "unknown flag", "refusing downgrade", "dependency cycle",
        "unsafe cache entry", "existing cache file invalid"
    )
    if any(pattern in msg for pattern in non_transient):
        return False
    transient_patterns = (
        "timed out", "timeout", "connection reset", "connection refused",
        "failed to connect to", "couldn't connect to server",
        "connection closed", "broken pipe", "temporary failure in name resolution",
        "could not resolve host", "name or service not known",
        "the remote end hung up unexpectedly", "rpc failed",
        "rate limit exceeded", "secondary rate limit",
        "public good verifier is not available", "network is unreachable",
        # gh could not initialize any Sigstore verifier (trust root fetch
        # failed); nothing was verified, so trying again is fail-closed.
        "error creating sigstore verifier", "no valid sigstore verifiers could be initialized",
        # macOS trust evaluation sporadically rejects GitHub's valid
        # certificate with this message. The connection was refused, so trying
        # again is fail-closed; other certificate errors stay final.
        "certificate is not standards compliant",
        "network failure", "server offline", "error creating asset temp dir",
        "incomplete read", "incompleteread", "retrieval incomplete",
        "http 408", "http 429", "http 500", "http 502", "http 503", "http 504",
        "http 522", "returned error: 522",
        # GitHub's signed blob redirect URL expired mid-flight; a fresh request
        # to the original URL is redirected with a new token.
        "http error 618", "jwt:expired",
        "502 bad gateway", "503 service unavailable", "504 gateway time-out", "504 gateway timeout",
        "bad gateway", "service unavailable", "gateway time-out", "gateway timeout",
        "internal server error",
        # GitHub GraphQL's generic server-side failure (it carries a request
        # id); the same query succeeds when sent again.
        "something went wrong while executing your query"
    )
    return any(pattern in msg for pattern in transient_patterns)

def canonical_name(value):
    if isinstance(value,str) and value.startswith('homebrew/core/'):value=value.removeprefix('homebrew/core/')
    if not isinstance(value,str) or not NAME.fullmatch(value) or '..' in value or len(value)>120:raise Error(f'Not a canonical core formula name: {value!r}')
    return value

def basename(value):
    if not isinstance(value,str) or not value or len(value)>240 or value in {'.','..'} or Path(value).name!=value or not re.fullmatch(r'[A-Za-z0-9@+_.-]+',value):raise Error(f'Unsafe artifact filename: {value!r}')
    return value

def require_sha(value,*,git=False):
    if not isinstance(value,str) or not (SHA1 if git else SHA256).fullmatch(value):raise Error('Invalid commit or SHA-256 digest')
    return value

def read_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_JSON:raise Error(f'Not a regular bounded JSON file: {path}')
    try:return json.loads(path.read_text())
    except (ValueError,UnicodeError) as exc:raise Error(f'Invalid JSON: {exc}') from exc

def write_json_new(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x') as h:json.dump(data,h,indent=2,sort_keys=True);h.write('\n')

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()

def validate_source_build_holds(holds):
    if not holds:return []
    if isinstance(holds,tuple):holds=list(holds)
    if not isinstance(holds,list) or len(holds)>50:raise Error('Invalid source-build holds')
    seen=set();normalized=[]
    for hold in holds:
        if not isinstance(hold,dict) or set(hold)!={'name','formula_sha256','dependencies'}:raise Error('Invalid source-build hold')
        name=canonical_name(hold['name'])
        if name in seen:raise Error('Duplicate source-build hold')
        seen.add(name);require_sha(hold['formula_sha256'])
        deps=hold['dependencies']
        if not isinstance(deps,list) or len(deps)>20:raise Error('Invalid source-build hold')
        dep_names=set();normalized_deps=[]
        for dep in deps:
            if not isinstance(dep,dict) or set(dep)!={'name','formula_sha256'}:raise Error('Invalid source-build hold')
            dep_name=canonical_name(dep['name'])
            if dep_name==name or dep_name in dep_names:raise Error('Invalid source-build hold')
            dep_names.add(dep_name);require_sha(dep['formula_sha256'])
            normalized_deps.append({**dep,'name':dep_name})
        normalized.append({**hold,'name':name,'dependencies':normalized_deps})
    return normalized

def source_build_held(holds,name,nodes):
    meta=nodes.get(name)
    if not isinstance(meta,dict):return False
    for hold in holds:
        if hold['name']!=name or hold['formula_sha256']!=meta.get('formula_sha256'):continue
        if all(isinstance(nodes.get(dep['name']),dict) and nodes[dep['name']].get('formula_sha256')==dep['formula_sha256'] for dep in hold['dependencies']):return True
    return False

def load_config():
    c=read_json(ROOT/'policy/config.json')
    if c.get('schema')!=1 or c.get('repository')!='adriank1410/homebrew-intel':raise Error('Unexpected configuration')
    require_sha(c['brew_commit'],git=True);require_sha(c['core_commit'],git=True)
    c['source_build_holds']=validate_source_build_holds(c.get('source_build_holds',[]))
    from .license_exceptions import validate_source_required_formula_exceptions
    c['source_required_formula_exceptions']=validate_source_required_formula_exceptions(c.get('source_required_formula_exceptions',{}))
    profiles=c.setdefault('build_profiles',{})
    if not isinstance(profiles,dict) or any(APPROVED_BUILD_PROFILES.get(name)!=value for name,value in profiles.items()):raise Error('Unsupported build profiles')
    return c

def source_build_blocklist(config):
    """Permit the explicitly reviewed LLVM profile while retaining other holds."""
    return [name for name in config.get('blocked_source_builds',[])
            if not (name=='llvm' and config.get('build_profiles',{}).get(name)==LLVM_NO_PGO)]

def validate_record(d,*,published=True):
    if not isinstance(d,dict) or set(d) not in (RECORD_KEYS,RECORD_KEYS|{'build_profile'}) or d.get('schema')!=1:raise Error('Unknown/incomplete record schema')
    n=canonical_name(d['name']);[require_sha(d[x]) for x in ('formula_sha256','recipe_sha256','sha256')];[require_sha(d[x],git=True) for x in ('core_commit','brew_commit','workflow_commit')]
    if 'build_profile' in d and (not isinstance(d['build_profile'],str) or APPROVED_BUILD_PROFILES.get(n)!=d['build_profile']):raise Error('Unsupported bottle build profile')
    if any(type(d[x]) is not int or d[x]<0 for x in ('revision','version_scheme')):raise Error('Invalid revision')
    if not isinstance(d['version'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,150}',d['version']):raise Error('Invalid version')
    if d['pkg_version']!=d['version']+(f'_{d["revision"]}' if d['revision'] else ''):raise Error('Version/revision mismatch')
    if d['tag']!='sequoia' or d['arch']!='x86_64' or d['cellar'] not in ('/usr/local/Cellar','any','any_skip_relocation'):raise Error('Wrong platform/cellar')
    fn=basename(d['filename']);prefix=f'{n}--{d["pkg_version"]}.sequoia.bottle'
    if not fn.startswith(prefix) or not re.fullmatch(re.escape(prefix)+r'(?:\.\d+)?\.tar\.gz',fn):raise Error('Bottle filename mismatch')
    if type(d['size']) is not int or not 0<d['size']<=MAX_ARTIFACT:raise Error('Invalid size')
    if not isinstance(d['run_id'],str) or not d['run_id'].isdigit():raise Error('Invalid run id')
    deps=d['runtime_dependencies']
    if not isinstance(deps,list) or len(deps)>1000:raise Error('Invalid dependencies')
    for dep in deps:
        if not isinstance(dep,dict) or set(dep)!={'name','pkg_version','formula_sha256'}:raise Error('Invalid dependency record')
        canonical_name(dep['name']);require_sha(dep['formula_sha256'])
    src=d['source']
    if not isinstance(src,dict) or set(src)!={'filename','sha256','size'} or not basename(src['filename']).endswith('.sources.tar.gz'):raise Error('Invalid source bundle')
    require_sha(src['sha256'])
    if type(src['size']) is not int or not 0<src['size']<=MAX_ARTIFACT:raise Error('Invalid source size')
    if published:
        if not isinstance(d['release'],str) or not TAG.fullmatch(d['release']):raise Error('Invalid immutable release')
    elif d['release'] is not None:raise Error('Unpublished record selects release')
    return d

def registry():
    out={}
    for p in sorted((ROOT/'registry').glob('*.json')):
        item=validate_record(read_json(p))
        if p.stem!=item['name'] or item['name'] in out:raise Error('Duplicate registry record')
        out[item['name']]=item
    return out

# Homebrew edits only a recipe's `bottle do` block when it rebuilds, adds or drops
# a bottle, or changes the block's metadata. Those edits change the file hash but
# not what is built, so they must not make a personal bottle look stale.
_BOTTLE_STANZA=re.compile(rb'^  bottle do\n(?:    [^\n]*\n)+  end\n\n?',re.MULTILINE)
CORE_RAW='https://raw.githubusercontent.com/Homebrew/homebrew-core'
_recipe_digests={}
_recipe_lookup_failure=None

class RecipeUnavailable(Error):"""GitHub could not be asked for an official recipe."""

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):raise Error('Unexpected recipe redirect')

def recipe_digest(text):
    """Hash a recipe without its bottle block; None when the block is ambiguous."""
    rest,count=_BOTTLE_STANZA.subn(b'',text)
    return None if count>1 or re.search(rb'^\s*bottle do\b',rest,re.MULTILINE) else hashlib.sha256(rest).hexdigest()

def _fetch_core_recipe(commit,path):
    """Read one official recipe, or None when that commit does not have it."""
    url=f'{CORE_RAW}/{commit}/{urllib.parse.quote(path)}'
    def pull():
        with urllib.request.build_opener(_NoRedirect()).open(url,timeout=30) as response:return response.read(MAX_JSON+1)
    try:return retry_transient(pull)
    except urllib.error.HTTPError as exc:
        if exc.code==404:return None
        raise RecipeUnavailable(f'Cannot read official recipe {path}: {exc}') from exc
    except (OSError,http.client.HTTPException) as exc:raise RecipeUnavailable(f'Cannot read official recipe {path}: {exc}') from exc

def _core_recipe_digest(sha,commit,path):
    """Digest of the official recipe with exactly this file hash, or None."""
    global _recipe_lookup_failure
    for key in (sha,(sha,commit,path)):
        if key in _recipe_digests:return _recipe_digests[key]
    # One failed lookup, already retried, ends lookups for this process.
    if _recipe_lookup_failure is not None:raise _recipe_lookup_failure
    try:text=_fetch_core_recipe(commit,path)
    except RecipeUnavailable as exc:_recipe_lookup_failure=exc;raise
    # The host is not trusted: only the file whose hash is already known counts.
    if text is None or hashlib.sha256(text).hexdigest()!=sha:_recipe_digests[(sha,commit,path)]=None;return None
    _recipe_digests[sha]=recipe_digest(text);return _recipe_digests[sha]

def same_recipe(meta,sha,commit,*,required=False):
    """Whether official recipe `sha`, as of core `commit`, differs from `meta` at most in its bottle block.

    Both files are fetched from homebrew-core and must match their known hashes.
    When GitHub cannot be reached, CI (`required`) stops instead of scheduling
    needless rebuilds; the client warns once and keeps the exact-hash rule.
    """
    if sha==meta['formula_sha256']:return True
    head,path=meta.get('tap_git_head'),meta.get('ruby_source_path')
    if not isinstance(head,str) or not SHA1.fullmatch(head) or not isinstance(path,str):return False
    if not re.fullmatch(r'Formula/(?:[a-z0-9]+/)?'+re.escape(meta['name'])+r'\.rb',path):return False
    known=_recipe_lookup_failure
    try:
        old=_core_recipe_digest(sha,commit,path)
        return old is not None and old==_core_recipe_digest(meta['formula_sha256'],head,path)
    except RecipeUnavailable as exc:
        if required:raise
        if known is None:print(f'Warning: {exc}; recipes that changed only in their bottle block count as changed.',file=sys.stderr)
        return False

def matching_record(meta,records,*,required=False):
    r=records.get(meta['name'])
    if not r or any(r[k]!=meta[k] for k in ('pkg_version','version_scheme')):return None
    return r if same_recipe(meta,r['formula_sha256'],r['core_commit'],required=required) else None

def brew_env(*,ci=False):
    env=os.environ.copy()
    for k in ('HOMEBREW_BUILD_FROM_SOURCE','HOMEBREW_INSTALL_FROM_API','HOMEBREW_DEVELOPER','HOMEBREW_DEBUG','RUBYOPT','RUBYLIB','GH_TOKEN','GITHUB_TOKEN','GH_ENTERPRISE_TOKEN','ACTIONS_ID_TOKEN_REQUEST_TOKEN','ACTIONS_ID_TOKEN_REQUEST_URL'):env.pop(k,None)
    env.update(HOMEBREW_NO_AUTO_UPDATE='1',HOMEBREW_NO_INSTALL_CLEANUP='1',HOMEBREW_NO_ANALYTICS='1',HOMEBREW_NO_ENV_HINTS='1',HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK='1',HOMEBREW_NO_ASK='1')
    if ci:env.update(HOMEBREW_NO_INSTALL_FROM_API='1',BUNDLE_RETRY='3',BUNDLE_TIMEOUT='30')
    return env

# Homebrew's default `brew test` limit is 5 minutes, sized for official arm64
# runners. Intel runners often build Python test resources from source (for
# example curl-impersonate's curl-cffi check, run 43592403848), which overruns it.
CI_FORMULA_TEST_TIMEOUT_SECS=20*60

def formula_test_env(*,ci=False):
    """Environment for `brew test` in CI, matching official Homebrew GitHub Actions."""
    env=brew_env(ci=ci)
    if ci:
        env['HOMEBREW_GITHUB_ACTIONS']='1'
        env.pop('GITHUB_ACTIONS_HOMEBREW_SELF_HOSTED',None)
        env['HOMEBREW_TEST_TIMEOUT_SECS']=str(CI_FORMULA_TEST_TIMEOUT_SECS)
    return env

def run(args,*,capture=True,input_text=None,env=None,cwd=None,timeout=None,echo=False):
    """Run once; echo captured diagnostics after completion without losing retry evidence."""
    try:p=subprocess.run(args,input=input_text,text=True,stdout=subprocess.PIPE if capture else None,stderr=subprocess.PIPE if capture else None,env=env,cwd=cwd,timeout=timeout)
    except OSError as exc:raise Error(f'Cannot execute {args[0]}: {exc}') from exc
    except subprocess.TimeoutExpired as exc:raise Error(f'{args[0]} timed out after {timeout}s') from exc
    if capture and echo:
        if p.stdout:print(p.stdout,end='')
        if p.stderr:print(p.stderr,end='',file=sys.stderr)
    if p.returncode:
        # Homebrew prints package-manager fetch failures on stdout.
        details=((p.stderr or '')+('\n'+p.stdout if echo and p.stdout else '')).strip() if capture else 'see output'
        raise Error(f'{args[0]} failed ({p.returncode}): {details}')
    return p.stdout or ''

def native(request,*,capture=True,ci=False,cache=None,source_seeds=None):
    env=brew_env(ci=ci)
    env.pop('HOMEBREW_INTELBREW_SOURCE_SEEDS',None)
    if cache is not None:env['HOMEBREW_CACHE']=os.fspath(cache)
    # brew keeps HOMEBREW_* variables; native_sources.rb reads this directory.
    if source_seeds is not None:env['HOMEBREW_INTELBREW_SOURCE_SEEDS']=os.fspath(source_seeds)
    out=run(['brew','ruby',str(ROOT/'libexec/native.rb')],input_text=json.dumps(request),capture=capture,env=env)
    if not capture:return None
    try:return json.loads(out)
    except ValueError as exc:raise Error('Native bridge returned non-JSON') from exc

def _runtime_test_deps(meta):
    deps=[]
    if not isinstance(meta,dict):return deps
    for edge in ('runtime','test'):
        values=meta.get(edge)
        if isinstance(values,list):deps.extend(values)
    return deps

def transient_source_builds(plan):
    """Unbottled source builds of LLVM and packages that only exist to link to it.

    Homebrew's unversioned llvm formula runs check-clang and check-llvm only
    while building a bottle. A compiler install uses --build-from-source and
    skips that suite. Other build tools keep their normal bottles.
    """
    nodes=plan.get('nodes') if isinstance(plan,dict) else None
    roots=plan.get('roots') if isinstance(plan,dict) else None
    if not isinstance(nodes,dict) or not isinstance(roots,list):return set()
    publish=set();pending=[root for root in roots if root in nodes]
    while pending:
        name=pending.pop()
        if name in publish:continue
        publish.add(name)
        pending.extend(dep for dep in _runtime_test_deps(nodes.get(name)) if dep in nodes and dep not in publish)
    llvm=nodes.get('llvm')
    if not isinstance(llvm,dict) or llvm.get('provider')!='build' or 'llvm' in publish:return set()
    transient={'llvm'};growing=True
    while growing:
        growing=False
        for name,meta in nodes.items():
            if name in transient or name in publish or not isinstance(meta,dict) or meta.get('provider')!='build':continue
            if any(dep in transient for dep in _runtime_test_deps(meta)):
                transient.add(name);growing=True
    return transient

def blocked_toolchain_source(plan, blocked=()):
    """Return a policy-blocked formula this plan would compile for another source build.

    A build-only edge may still install that formula with --build-from-source.
    A runtime or test edge, such as rust or lld on llvm, compiles a second
    toolchain in the same job. That closure does not finish inside the
    hosted six-hour limit, so CI must not start it.
    """
    nodes=plan.get('nodes') if isinstance(plan,dict) else None
    if not isinstance(nodes,dict):return None
    blocked_names=set(blocked)
    if not blocked_names:return None
    building=[name for name,meta in nodes.items() if isinstance(meta,dict) and meta.get('provider')=='build']
    for name in sorted(set(building) & blocked_names):
        for other in building:
            if other!=name and name in _runtime_test_deps(nodes.get(other)):return name
    return None

# Installed-state reasons that stop a plan; the text is the client error message.
LOCAL_BLOCKS={'installed_options_or_head':'Options/HEAD needs review','foreign_install':'Foreign install','installed_newer':'Refusing downgrade','pinned':'Pinned formula would change'}
class Planner:
    def __init__(self,inspect,records,*,build=False,max_nodes=400,blocked=(),holds=(),allow_drift_as_missing=False):self.inspect=inspect;self.records=records;self.build=build;self.max_nodes=max_nodes;self.blocked=set(blocked);self.holds=validate_source_build_holds(holds);self.allow_drift_as_missing=allow_drift_as_missing;self.nodes={}
    def make(self,roots):
        requested=list(dict.fromkeys(canonical_name(n) for n in roots))
        if not requested:raise Error('At least one formula required')
        self.nodes={};pending=set(requested)
        while pending:
            if len(self.nodes)+len(pending)>self.max_nodes:raise Error(f'Dependency graph exceeds {self.max_nodes} nodes')
            batch=sorted(pending);pending.clear();fetched=self.inspect(batch)
            if set(fetched)!=set(batch):raise Error('Incomplete metadata/alias')
            for name in batch:
                m=dict(fetched[name])
                if m.get('name')!=name or m.get('tap')!='homebrew/core':raise Error(f'Non-core or renamed formula: {name}')
                require_sha(m['formula_sha256'])
                if m.get('disabled') or not m.get('version'):raise Error(f'Disabled/non-stable: {name}')
                blocked_state='installed_options_or_head' if m.get('installed_options') or m.get('installed_head') else 'foreign_install' if m.get('foreign_install') else 'installed_newer' if m.get('installed_newer') else 'pinned' if m.get('pinned') and not m.get('installed_current') else None
                if blocked_state and not self.allow_drift_as_missing:raise Error(f'{LOCAL_BLOCKS[blocked_state]}: {name}')
                if type(m.get('vcs_source')) is not bool:raise Error(f'Invalid source strategy metadata: {name}')
                # Client `upgrade --available` only: a formula this Mac's state
                # blocks is unavailable, so its roots are skipped like any
                # other missing provider instead of stopping every root.
                if blocked_state:m.update(provider='missing',dependencies=[],blocked=blocked_state);self.nodes[name]=m;continue
                provider='installed' if m.get('installed_current') and not self.build else 'official' if m.get('official_bottle') else 'personal' if matching_record(m,self.records,required=self.build) else 'build' if self.build else 'missing'
                if provider=='build' and name in self.blocked and name in requested:raise Error(f'Source build excluded by policy: {name}')
                if provider=='build' and m['vcs_source'] and m.get('pinned_git_source') is not True and m.get('pinned_svn_source') is not True:raise Error(f'VCS source needs review: {name}')
                # Homebrew refuses `depends_on arch:` it cannot meet before compiling, so such
                # a build can only fail; report it as blocked instead of scheduling it.
                if self.build and 'arch_unsupported' in m and type(m['arch_unsupported']) is not bool:raise Error(f'Invalid architecture metadata: {name}')
                if provider=='build' and m.get('arch_unsupported') is True:raise Error(f'Requires another CPU architecture (depends_on arch): {name}')
                deps=set(m.get('runtime',[]))
                if provider=='build':deps.update(m.get('build',[]));deps.update(m.get('test',[]))
                m.update(provider=provider,dependencies=sorted(deps));self.nodes[name]=m;pending.update(deps-set(self.nodes))
            pending.difference_update(self.nodes)
        stale=set()
        for name,m in self.nodes.items():
            if m['provider']!='personal':continue
            rec=self.records[name]
            for dep in rec['runtime_dependencies']:
                actual=self.nodes.get(dep['name'])
                # The dependency hash was taken from the same core commit as the record's own recipe.
                if actual is None or actual['pkg_version']!=dep['pkg_version'] or not same_recipe(actual,dep['formula_sha256'],rec['core_commit'],required=self.build):
                    if not self.build and not self.allow_drift_as_missing:raise Error(f'Personal bottle dependency drift: {name} -> {dep["name"]}; rebuild needed')
                    stale.add(name)
        if stale:return Planner(self.inspect,{n:r for n,r in self.records.items() if n not in stale},build=self.build,max_nodes=self.max_nodes,blocked=self.blocked,holds=self.holds,allow_drift_as_missing=self.allow_drift_as_missing).make(requested)
        ordered=[];visiting=[];done=set()
        def visit(name):
            if name in done:return
            if name in visiting:raise Error('Dependency cycle: '+' -> '.join(visiting+[name]))
            visiting.append(name)
            for dep in self.nodes[name]['dependencies']:visit(dep)
            visiting.pop();done.add(name);ordered.append(name)
        for n in requested:visit(n)
        plan={'schema':1,'roots':requested,'order':ordered,'nodes':self.nodes}
        transient=transient_source_builds(plan)
        held=sorted(name for name,meta in self.nodes.items() if meta.get('provider')=='build' and name not in transient and (name in self.blocked or source_build_held(self.holds,name,self.nodes)))
        if held:raise Error(f'Source build excluded by policy: {held[0]}')
        return plan

def ensure_complete(plan):
    missing=[n for n in plan['order'] if plan['nodes'][n]['provider']=='missing']
    if missing:raise Error('No compatible matching bottle; nothing installed: '+', '.join(missing))

def artifact_url(repository,record,filename=None):
    validate_record(record)
    if repository!='adriank1410/homebrew-intel':raise Error('Unexpected artifact repository')
    name=basename(filename or record['filename'])
    if name not in {record['filename'],record['source']['filename']}:raise Error('Filename not in inventory')
    return f'https://github.com/{repository}/releases/download/{record["release"]}/{urllib.parse.quote(name)}'

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        u=urllib.parse.urlparse(newurl)
        if u.scheme!='https' or u.hostname not in {'github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'} or u.username or u.password:raise Error('Unexpected artifact redirect')
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def download(url,target,expected_sha,expected_size):
    require_sha(expected_sha);u=urllib.parse.urlparse(url)
    if not 0<expected_size<=MAX_ARTIFACT or u.scheme!='https' or u.hostname!='github.com' or u.username or u.password:raise Error('Invalid artifact URL/size')
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_file():raise Error('Unsafe cache entry')
        if target.stat().st_size==expected_size and digest(target)==expected_sha:return target
        raise Error(f'Existing cache file invalid; retained: {target}')
    target.parent.mkdir(parents=True,exist_ok=True);part=target.with_name(target.name+f'.partial-{os.getpid()}');opener=urllib.request.build_opener(SafeRedirect())
    h=hashlib.sha256();total=0
    def seed_from_partial():
        nonlocal h,total
        h=hashlib.sha256();total=0
        if not part.exists():return
        if part.is_symlink() or not part.is_file():raise Error('Unsafe partial download')
        size=part.stat().st_size
        if size<=0 or size>expected_size:
            part.unlink(missing_ok=True);return
        with part.open('rb') as existing:
            for chunk in iter(lambda:existing.read(1024*1024),b''):
                total+=len(chunk);h.update(chunk)
        if total!=size:
            part.unlink(missing_ok=True);h=hashlib.sha256();total=0
        elif total==expected_size:
            if h.hexdigest()==expected_sha:
                return
            part.unlink(missing_ok=True);h=hashlib.sha256();total=0
    def pull():
        nonlocal h,total
        seed_from_partial()
        if total==expected_size and h.hexdigest()==expected_sha:
            return
        headers={}
        if total>0:headers['Range']=f'bytes={total}-'
        request=urllib.request.Request(url,headers=headers)
        with opener.open(request,timeout=60) as response:
            status=response.getcode()
            if total>0 and status==200:
                part.unlink(missing_ok=True);h=hashlib.sha256();total=0;mode='xb'
            elif total>0 and status==206:
                content_range=response.headers.get('Content-Range','')
                match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+|\*)',content_range or '')
                if not match or int(match.group(1))!=total:
                    raise Error(f'Unexpected Content-Range for resume: {content_range!r}')
                if match.group(3)!='*' and int(match.group(3))!=expected_size:
                    raise Error(f'Unexpected Content-Range total: {content_range!r}')
                mode='ab'
            elif total>0:
                raise Error(f'Unexpected resume HTTP status: {status}')
            else:
                mode='xb'
            with part.open(mode) as out:
                while True:
                    chunk=response.read(1024*1024)
                    if not chunk:break
                    total+=len(chunk)
                    if total>expected_size:raise Error('Artifact exceeds expected length')
                    out.write(chunk);h.update(chunk)
    try:retry_transient(pull,settings=download_retry_settings())
    except Error:raise
    except (OSError,ValueError,http.client.IncompleteRead) as exc:
        raise Error(f'Download failed; partial retained at {part}: {exc}') from exc
    if total!=expected_size or h.hexdigest()!=expected_sha:raise Error(f'Checksum/size mismatch; retained at {part}')
    os.link(part,target)
    # The link leaves two names for one file; without this the bottle's space
    # is not freed when the cache entry is deleted.
    try:part.unlink()
    except OSError:pass
    return target

def check_bottle(path,record,*,license_notices=None):
    validate_record(record,published=record['release'] is not None)
    if path.is_symlink() or path.stat().st_size!=record['size'] or digest(path)!=record['sha256']:raise Error('Bottle digest/size mismatch')
    base=PurePosixPath(record['name'],record['pkg_version']);recipe_name=str(base/'.brew'/(record['name']+'.rb'));tab_name=str(base/'INSTALL_RECEIPT.json');recipe=tab=None;seen=set();symlinks=set();regular={};expanded=0
    required_notices={str(base/basename(name)):require_sha(sha) for name,sha in (license_notices or {}).items()}
    found_notices=set()
    try:
        with tarfile.open(path,'r:gz') as ar:
            for entry in ar:
                name=PurePosixPath(entry.name);norm=str(name)
                if name.is_absolute() or '..' in name.parts or norm in seen:raise Error('Unsafe/duplicate archive member')
                seen.add(norm)
                if entry.issym():symlinks.add(name)
                if len(seen)>250000:raise Error('Too many archive members')
                if not (name==PurePosixPath(record['name']) or name==base or base in name.parents):raise Error('Files outside declared keg')
                if not (entry.isfile() or entry.isdir() or entry.issym() or entry.islnk()):raise Error('Unsupported special file')
                if entry.islnk():
                    target=PurePosixPath(entry.linkname)
                    if target.is_absolute() or '..' in target.parts or str(target) not in regular:
                        raise Error('Unsafe or unresolved archive hard link')
                    expanded+=regular[str(target)]
                elif entry.isfile():regular[norm]=entry.size
                expanded+=entry.size
                if expanded>15_000_000_000:raise Error('Expansion budget exceeded')
                if norm in required_notices:
                    if not entry.isfile() or not 0<entry.size<=MAX_JSON:raise Error('Invalid required license notice')
                    notice=ar.extractfile(entry).read(MAX_JSON+1)
                    if hashlib.sha256(notice).hexdigest()!=required_notices[norm]:raise Error('Required license notice changed; review needed')
                    found_notices.add(norm)
                if norm in {recipe_name,tab_name}:
                    if not entry.isfile() or entry.size>MAX_JSON:raise Error('Invalid embedded metadata')
                    value=ar.extractfile(entry).read(MAX_JSON+1)
                    if norm==recipe_name:recipe=value
                    else:tab=json.loads(value)
    except (tarfile.TarError,ValueError,OSError) as exc:raise Error(f'Invalid bottle archive: {exc}') from exc
    for filename in seen:
        if any(parent in symlinks for parent in PurePosixPath(filename).parents):raise Error('Bottle writes beneath archive symlink')
    if found_notices!=set(required_notices):raise Error('Required license notice missing')
    if recipe is None or hashlib.sha256(recipe).hexdigest()!=record['recipe_sha256']:raise Error('Embedded formula differs')
    if not isinstance(tab,dict) or tab.get('source',{}).get('tap')!='homebrew/core' or not tab.get('built_as_bottle'):raise Error('Bottle does not retain core identity')
