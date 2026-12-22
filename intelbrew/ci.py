# SPDX-License-Identifier: BSD-2-Clause
"""Build and verification stages. This module refuses to mutate non-CI hosts."""
from __future__ import annotations
import argparse, copy, hashlib, io, json, os, re, shutil, subprocess, sys, tarfile, tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path, PurePosixPath
from .archive_notices import archive_notices
from .build_sources import MAX_FILES as MAX_BUILD_SOURCE_FILES, collect_build_sources
from .build_profiles import (prepare_build_profile, profile_recipe_name, profile_resources_error,
                             recipe_sha256, variant_recipe)
from .cli import attest
from .core import (MAX_JSON, ROOT, Error, Planner, artifact_url, basename, blocked_toolchain_source,
                   brew_env, formula_test_env, canonical_name, check_bottle, digest, download, load_config, native,
                   read_json, registry, require_sha, retry_transient, run, transient_source_builds,
                   validate_record, write_json_new, source_build_blocklist, LLVM_NO_PGO,
                   APPROVED_BUILD_PROFILES, OPENJDK_INTEL_BOOT_JDK_26)
from .license_exceptions import (
    LICENSE_FILE_RE, fetch_verified_https, match_license_members,
    resolve_source_requirement, stable_source_from_recipe)
from .repeatable_holds import (
    RepeatableHold, classify_build_failure, consecutive_matches, describe_hold,
    hold_descriptor, load_failure_history, make_failure_record, write_failure_record)

BOTTLE_OPTIONS = ("--json", "--no-rebuild")
# Large dependency bundles (notably Node plus its npm tree) can contain many
# notice paths, most of them carrying identical text. Deduplicate each source
# archive by content and retain a finite bound for genuinely distinct notices.
MAX_SOURCE_NOTICES = 100_000


def _failure_dir() -> Path:
    base=Path(os.environ.get("INTELBREW_FAILURE_DIR") or os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    return base/"intelbrew-failure"


def _write_github_output(**values):
    path=os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path,"a",encoding="utf-8") as handle:
        for key,value in values.items():
            handle.write(f"{key}={value}\n")


def _notice(message:str)->None:
    print(f"::notice::{message}",file=sys.stderr,flush=True)
    summary=os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary,"a",encoding="utf-8") as handle:
            handle.write("\n### Repeatable source-build hold\n\n")
            handle.write(message+"\n")


def _maybe_raise_prior_hold(root,plan,records,config)->None:
    if not isinstance((plan.get("nodes") or {}).get(root),dict):
        return
    history=load_failure_history(config["repository"],root) if os.environ.get("GITHUB_ACTIONS") else []
    # Without a signature we only skip when two records already agree on this pair.
    if len(history)<2 or history[0].get("signature")!=history[1].get("signature"):
        return
    descriptor=hold_descriptor(root,plan,records,history[0]["signature"])
    if descriptor is None:
        return
    if consecutive_matches(history,descriptor,history[0]["signature"])<2:
        return
    record=make_failure_record(descriptor,history[0]["signature"],os.environ.get("GITHUB_RUN_ID",""))
    write_failure_record(_failure_dir(),record)
    raise RepeatableHold(describe_hold(descriptor,history[0]["signature"],2))


def _maybe_convert_repeatable_hold(root,plan,records,config,output:str)->None:
    signature=classify_build_failure(output)
    if signature is None:
        return
    descriptor=hold_descriptor(root,plan,records,signature)
    if descriptor is None:
        return
    history=load_failure_history(config["repository"],root) if os.environ.get("GITHUB_ACTIONS") else []
    evidence=consecutive_matches(history,descriptor,signature)
    record=make_failure_record(descriptor,signature,os.environ.get("GITHUB_RUN_ID",""))
    write_failure_record(_failure_dir(),record)
    if evidence>=1:
        raise RepeatableHold(describe_hold(descriptor,signature,evidence+1))


def require_ci_mac() -> None:
    expected={"GITHUB_ACTIONS":"true","RUNNER_ENVIRONMENT":"github-hosted","RUNNER_OS":"macOS","RUNNER_ARCH":"X64"}
    if any(os.environ.get(k)!=v for k,v in expected.items()):raise Error("This operation is restricted to ephemeral GitHub-hosted Intel macOS runners")
    require_sha(os.environ.get("INTELBREW_CORE_COMMIT"),git=True);require_sha(os.environ.get("GITHUB_SHA"),git=True)


def sync_registry(commit: str | None = None, *, force: bool = False) -> str:
    """Synchronize the local registry/ directory with origin/main or a specific commit in CI."""
    if not force and os.environ.get("GITHUB_ACTIONS") != "true":
        return require_sha(os.environ.get("GITHUB_SHA", "0" * 40), git=True)
    target = commit or "main"
    if commit:
        has_commit = subprocess.run(["git", "cat-file", "-e", commit],
                                    cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if has_commit:
            shutil.rmtree(ROOT / "registry", ignore_errors=True)
            run(["git", "checkout", commit, "--", "registry"], cwd=ROOT)
            return commit
    retry_transient(lambda: run(["git", "fetch", "--depth=1", "origin", target], cwd=ROOT))
    resolved = run(["git", "rev-parse", "FETCH_HEAD"], cwd=ROOT).strip()
    require_sha(resolved, git=True)
    shutil.rmtree(ROOT / "registry", ignore_errors=True)
    run(["git", "checkout", resolved, "--", "registry"], cwd=ROOT)
    return resolved


def permissive_license(expression, allowed:set[str], *, depth:int=0)->bool:
    if depth>12:return False
    if isinstance(expression,dict):
        if len(expression)!=1 or next(iter(expression),None) not in {"any_of","all_of"}:return False
        terms=next(iter(expression.values()))
        return isinstance(terms,list) and 0<len(terms)<=64 and all(permissive_license(x,allowed,depth=depth+1) for x in terms)
    if not isinstance(expression,str) or len(expression)>4096:return False
    tokens=re.findall(r"[A-Za-z0-9][A-Za-z0-9.+-]*|[()]",expression)
    if "".join(tokens)!=re.sub(r"\s+","",expression) or not tokens:return False
    want,par=True,0
    for token in tokens:
        if want:
            if token=="(":par+=1
            elif token in allowed:want=False
            else:return False
            if par>12:return False
        elif token in {"AND","OR"}:want=True
        elif token==")" and par:par-=1
        else:return False
    return not want and par==0


def _string_license_requirements(expression:str,config:dict):
    if len(expression)>4096:return None
    tokens=re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*|[()]",expression)
    if not tokens or len(tokens)>256 or "".join(tokens)!=re.sub(r"\s+","",expression):return None
    permissive=set(config["permissive_license_tokens"]);source=set(config.get("source_required_license_tokens",()))
    exceptions=set(config.get("source_required_license_exceptions",()))
    position=0
    def primary(depth):
        nonlocal position
        if depth>12 or position>=len(tokens):raise ValueError
        token=tokens[position]
        if token=="(":
            position+=1;requirements=or_expression(depth+1)
            if position>=len(tokens) or tokens[position]!=")":raise ValueError
            position+=1;return requirements,None
        if token in {"AND","OR","WITH",")"}:raise ValueError
        position+=1
        if token in permissive:return (),token
        if token in source:return (token,),token
        raise ValueError
    def with_expression(depth):
        nonlocal position
        requirements,license_id=primary(depth)
        if position<len(tokens) and tokens[position]=="WITH":
            if license_id is None or position+1>=len(tokens):raise ValueError
            exception=tokens[position+1]
            if exception in {"AND","OR","WITH","(",")"}:raise ValueError
            pair=f"{license_id} WITH {exception}"
            if pair not in exceptions:raise ValueError
            position+=2;return (pair,)
        return requirements
    def and_expression(depth):
        nonlocal position
        requirements=with_expression(depth)
        while position<len(tokens) and tokens[position]=="AND":
            position+=1;other=with_expression(depth)
            requirements=tuple(sorted(set(requirements)|set(other)))
        return requirements
    def or_expression(depth):
        nonlocal position
        choices=[and_expression(depth)]
        while position<len(tokens) and tokens[position]=="OR":
            position+=1;choices.append(and_expression(depth))
        return min(choices,key=lambda item:(len(item),item))
    try:
        result=or_expression(0)
        return result if position==len(tokens) else None
    except ValueError:return None


def _license_requirements(expression,config:dict,*,depth:int=0):
    if depth>12:return None
    if isinstance(expression,str):return _string_license_requirements(expression,config)
    if permissive_license(expression,set(config["permissive_license_tokens"])):return ()
    source=set(config.get("source_required_license_tokens",()))
    if not isinstance(expression,dict) or len(expression)!=1:return None
    key,value=next(iter(expression.items()))
    if key in {"any_of","all_of"}:
        if not isinstance(value,list) or not 0<len(value)<=64:return None
        choices=[_license_requirements(item,config,depth=depth+1) for item in value]
        if key=="any_of":
            valid=[item for item in choices if item is not None]
            return min(valid,key=lambda item:(len(item),item)) if valid else None
        if any(item is None for item in choices):return None
        return tuple(sorted({token for item in choices for token in item}))
    if (key in source and isinstance(value,dict) and set(value)=={"with"}
            and isinstance(value["with"],str)):
        pair=f'{key} WITH {value["with"]}'
        if pair in config.get("source_required_license_exceptions",()):return (pair,)
    return None


def _license_renewal_helpers(meta,config):
    if not os.environ.get("GITHUB_ACTIONS"):
        return {}
    return {
        "stable_source": lambda name: stable_source_from_recipe(meta, meta.get("core_commit") or meta.get("tap_git_head") or config["core_commit"]),
        "fetch_archive": fetch_verified_https,
    }


def allowed_redistribution(meta:dict,config:dict,log=None)->tuple[str,...]:
    expression=meta.get("license")
    requirements=_license_requirements(expression,config)
    if requirements is not None:return requirements
    helpers=_license_renewal_helpers(meta,config)
    before=len(log) if log is not None else 0
    requirements=resolve_source_requirement(meta,config,log=log,**helpers)
    if requirements is not None:
        if log is not None and len(log)>before:
            event=log[-1]
            print(
                f"intelbrew CI: renewed source-required exception for {event['name']} "
                f"(formula {event['previous_formula_sha256'][:12]} -> {event['formula_sha256'][:12]}, "
                f"license file unchanged)",
                file=sys.stderr, flush=True)
            print(
                f"::notice::Renewed source-required exception for {event['name']}: "
                f"source checksum matches the recipe and {event['license_file']} is bit-identical "
                f"to the reviewed license ({event['license_sha256']})",
                file=sys.stderr, flush=True)
        return requirements
    exception=config["redistribution_exceptions"].get(meta["name"],{})
    if exception.get("formula_sha256")==meta["formula_sha256"] and isinstance(exception.get("review"),str) and len(exception["review"].strip())>=30:return ()
    raise Error(f'{meta["name"]}: redistribution review required for {expression!r}')


def runtime_closure(name:str,nodes:dict)->list[str]:
    seen=set()
    def visit(item):
        for dep in nodes[item]["runtime"]:
            if dep not in seen:seen.add(dep);visit(dep)
    visit(name);return sorted(seen)


def transient_builds(plan:dict)->set[str]:
    """Return source builds installed only to compile published packages."""
    return transient_source_builds(plan)


def _brew_install_args(name:str,transient:set[str])->list[str]:
    mode="--build-from-source" if name in transient else "--build-bottle"
    return ["brew","install",mode,"--no-ask",f"homebrew/core/{name}"]


# Deliberately Intel-only: build() runs only on the Sequoia Intel runner
# (require_ci_mac), where Homebrew's prefix is /usr/local.
BREW_PREFIX=Path("/usr/local")


def _build_dependencies(name:str,nodes:dict)->set[str]:
    """Return the kegs a source build of ``name`` may see: its declared dependencies and their runtime closures.

    A pinned Subversion source is exported with ``svn`` from the prefix, so
    such a build also keeps subversion linked, whether the plan or the
    bootstrap installed it.
    """
    allowed=set()
    for dep in nodes[name]["dependencies"]:
        allowed.add(dep);allowed.update(runtime_closure(dep,nodes))
    if nodes[name].get("pinned_svn_source") is True:allowed.add("subversion")
    return allowed


def _linked_kegs()->set[str]:
    linked=BREW_PREFIX/"var/homebrew/linked"
    return {entry.name for entry in linked.iterdir() if entry.is_symlink()} if linked.is_dir() else set()


def _relink_state(names:list[str],link:bool,env:dict)->list[str]:
    """Link or unlink ``names`` in one brew call, falling back to one call per keg.

    Returns the kegs still in the wrong state, as Homebrew's linked-keg
    records show it.
    """
    verb="link" if link else "unlink"
    def pending():
        current=_linked_kegs();return [n for n in names if (n in current)!=link]
    if not names:return []
    try:run(["brew",verb,*names],capture=True,env=env)
    except Error:
        for dep in pending():
            try:run(["brew",verb,dep],capture=True,env=env)
            except Error:pass
    return pending()


@contextmanager
def _hide_undeclared_kegs(name:str,plan:dict,env:dict):
    """Unlink every linked keg that ``name`` does not declare, for the duration of its build.

    On Intel the prefix is /usr/local, which the compiler and linker search by
    default. A keg linked there by an earlier build in the same job is found
    without being declared: python@3.15 linked gettext's libintl after gettext
    was built for another package, and verification rejected the undeclared
    linkage. Homebrew's own bottle builders start each formula from a clean
    prefix; unlinking keeps the kegs (and their opt links) while removing them
    from the default search paths. This covers bottles installed earlier in the
    plan and bootstrap installs such as subversion as well as source builds.
    Only kegs Homebrew records as linked are touched, so keg-only formulae are
    never force-linked afterwards.
    """
    allowed=_build_dependencies(name,plan["nodes"])
    hidden=sorted(_linked_kegs()-allowed-{name})
    if hidden:print(f"intelbrew CI: hiding undeclared kegs while building {name}: {', '.join(hidden)}",flush=True)
    unlinked=[]
    try:
        still_linked=_relink_state(hidden,False,env)
        unlinked=[dep for dep in hidden if dep not in still_linked]
        if still_linked:raise Error(f"Cannot unlink kegs undeclared by {name}: {', '.join(still_linked)}")
        yield hidden
    finally:
        failed=_relink_state(unlinked,True,env)
        if failed:print(f"::warning::Cannot relink {', '.join(failed)} after building {name}",file=sys.stderr,flush=True)
        if failed and sys.exc_info()[0] is None:raise Error(f"Cannot relink kegs hidden while building {name}: {', '.join(failed)}")

MAX_SEED_BYTES = 2_000_000_000


def _previous_source_seeds(name:str,records:dict,config:dict,work:Path)->Path|None:
    """Extract the inputs of the root's previously published source bundle.

    The files are named by SHA-256 and are only candidates: native_sources.rb
    uses one solely when it matches the pinned formula checksum, after the
    upstream download returned different bytes or failed. Any problem here
    means no seeds, never a weaker check.
    """
    record=records.get(name) if isinstance(records,dict) else None
    if not isinstance(record,dict) or not record.get("release"):return None
    try:
        source=record["source"];repository=config["repository"]
        bundle=work/f"{name}-previous-sources"/basename(source["filename"])
        download(artifact_url(repository,record,source["filename"]),bundle,source["sha256"],source["size"])
        attest(bundle,repository,record["workflow_commit"])
        seeds=work/f"{name}-source-seeds";seeds.mkdir()
        total=0;count=0
        with tarfile.open(bundle,"r:gz") as archive:
            index_member=archive.getmember("sources.json")
            if not index_member.isfile() or index_member.size>MAX_JSON:raise Error("Invalid source index")
            index=json.loads(archive.extractfile(index_member).read(MAX_JSON+1))
            resources=index.get("resources") if isinstance(index,dict) else None
            if not isinstance(resources,list) or len(resources)>400:raise Error("Invalid source resource index")
            for item in resources:
                if not isinstance(item,dict):raise Error("Invalid source resource")
                filename=item.get("filename");expected=require_sha(item.get("sha256"))
                if not isinstance(filename,str) or not filename.startswith("inputs/") or not _safe_archive_name(filename):
                    raise Error("Invalid source resource path")
                target=seeds/expected
                if target.exists():continue
                member=archive.getmember(filename)
                total+=member.size
                if not member.isfile() or total>MAX_SEED_BYTES:raise Error("Source input is not a bounded regular file")
                handle=archive.extractfile(member);part=seeds/f".{expected}.partial";value=hashlib.sha256()
                with part.open("xb") as out:
                    for chunk in iter(lambda:handle.read(1024*1024),b""):value.update(chunk);out.write(chunk)
                if value.hexdigest()!=expected:part.unlink();raise Error("Source input checksum mismatch")
                part.rename(target);count+=1
        if not count:return None
        print(f"intelbrew CI: prepared {count} checksum-gated source input(s) from {record['release']}",flush=True)
        return seeds
    except (Error,OSError,ValueError,KeyError,TypeError,tarfile.TarError,EOFError) as exc:
        print(f"intelbrew CI: previously published sources for {name} are unavailable: {exc}",flush=True)
        return None


def _prepare_source_sets(names,work:Path,*,records=None,config=None):
    caches={};sources={}
    for name in names:
        cache=work/f"{name}-cache";cache.mkdir();caches[name]=cache
        request={"mode":"sources","name":name}
        try:
            sources[name]=native(request,ci=True,cache=cache)
        except Error as exc:
            # Upstream hosts can start serving bot challenges for unchanged
            # archives. Retry once with byte-identical inputs from our own
            # previous release; the recipe checksum still decides.
            seeds=_previous_source_seeds(name,records or {},config or {},work)
            if seeds is None:raise
            reason=(str(exc).strip().splitlines() or ["unknown error"])[-1][:300]
            print(f"intelbrew CI: {name} source fetch failed ({reason}); retrying with previously published inputs",flush=True)
            sources[name]=native(request,ci=True,cache=cache,source_seeds=seeds)
    return caches,sources


def _profile_sources(name:str,prepared:dict,cache:Path)->dict:
    """Recollect sources from the applied variant, keeping canonical recipe identity.

    A resource-swapping profile must publish the inputs that were actually
    built, not the upstream resource it replaced.
    """
    collected=native({"mode":"sources","name":name},ci=True,cache=cache)
    variant=Path(prepared["profile_recipe_path"])
    if (not isinstance(collected,dict) or collected.get("formula_sha256")!=hashlib.sha256(variant.read_bytes()).hexdigest()
            or collected.get("recipe_sha256")!=prepared["recipe_sha256"]):raise Error("Build profile sources do not match the applied variant")
    problem=profile_resources_error(prepared["build_profile"],collected.get("resources"))
    if problem:raise Error(f"{problem}; review needed")
    return {**prepared,"resources":collected["resources"]}


def _build_env(cache:Path):
    env=brew_env(ci=True);env["HOMEBREW_CACHE"]=str(cache);return env


def _prefetch_build_inputs(name: str, env: dict[str, str]) -> None:
    """Populate Homebrew's source cache before starting an expensive build."""
    retry_transient(lambda: run(
        ["brew", "fetch", "--build-bottle", "--retry", "--formula", f"homebrew/core/{name}"],
        env=env, echo=True
    ))


def _safe_archive_name(value:str)->bool:
    path=PurePosixPath(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts


_UNSAFE_GENERATED_FILENAME = re.compile(r"[^A-Za-z0-9@+_.-]")


def _generated_basename(value:str)->str:
    """Map an untrusted source basename to a safe bounded artifact name."""
    raw=PurePosixPath(value).name
    safe=_UNSAFE_GENERATED_FILENAME.sub("_",raw)[:200]
    if not safe or safe in {".",".."}:safe="_"
    return safe


def _building_text(name:str,core_commit:str,brew_commit:str,requirements=(),build_profile=None)->bytes:
    altered=("\nThis is a Homebrew-packaged and patched build, not an unmodified upstream "
             "Info-ZIP release. The recipe and indexed patch archive identify every applied change.\n"
             if "Info-ZIP" in requirements else "")
    profile_text=(
        "Build profile: llvm-no-pgo. The LLVM PGO bootstrap is disabled; all other recipe steps are retained.\n"
        "recipe/llvm.rb is the canonical upstream recipe. recipe/llvm-no-pgo.rb is the executed variant.\n"
        "Before rebuilding, copy recipe/llvm-no-pgo.rb to the pinned core checkout at Formula/l/llvm.rb.\n\n"
        if build_profile==LLVM_NO_PGO else
        "Build profile: openjdk-intel-boot-jdk-26. Only the macOS boot-jdk resource is replaced by the official "
        "macOS x64 JDK 26.0.2.1 build, because upstream's JDK 27 boot JDK is AArch64-only; all other recipe steps are retained.\n"
        "recipe/openjdk.rb is the canonical upstream recipe. recipe/openjdk-intel-boot-jdk-26.rb is the executed variant.\n"
        "Before rebuilding, copy recipe/openjdk-intel-boot-jdk-26.rb to the pinned core checkout at Formula/o/openjdk.rb.\n\n"
        if build_profile==OPENJDK_INTEL_BOOT_JDK_26 else "")
    return (f"Build inputs for homebrew/core/{name}\n\n"
            f"Homebrew/brew: https://github.com/Homebrew/brew/tree/{brew_commit}\n"
            f"Homebrew/core: https://github.com/Homebrew/homebrew-core/tree/{core_commit}\n\n"
            f"{profile_text}Rebuild command: brew install --build-bottle homebrew/core/{name}\n\n"
            "Use the pinned recipe in recipe/ with the commits above. sources.json lists the "
            "original source archives and their hashes. Its build_sources labels preserve the "
            "original Go or Cargo cache paths for files stored in build-inputs/. Restore their indexed "
            "modes after copying. For cargo/git-symlinks/<repo>/<rev>.json, recreate each symlinks "
            "entry at cargo/git/checkouts/<checkout>/<path> using its relative target, after "
            "restoring regular files. Cargo registry/index contains resolution metadata. Build output "
            "can vary with the build environment and is not guaranteed to be bit-for-bit identical.\n"
            f"{altered}").encode()


NOTICE_SECTION_KEYS = {"sha256", "section_start", "section_end"}
MAX_NOTICE_SECTION_MARKER = 200


def normalize_notice_members(notice_members):
    """Accept exact-path SHA pins or a version-independent section pin."""
    if not notice_members:
        return {}
    if not isinstance(notice_members, dict) or len(notice_members) > 50:
        raise Error("Invalid pinned source license notices")
    normalized = {}
    for member, pin in notice_members.items():
        if not isinstance(member, str) or LICENSE_FILE_RE.fullmatch(member) is None:
            raise Error("Invalid pinned source license notice path")
        if isinstance(pin, str):
            normalized[member] = require_sha(pin)
            continue
        if not isinstance(pin, dict) or set(pin) != NOTICE_SECTION_KEYS:
            raise Error("Invalid pinned source license notice")
        start, end = pin["section_start"], pin["section_end"]
        if (not isinstance(start, str) or not start or len(start) > MAX_NOTICE_SECTION_MARKER
                or not isinstance(end, str) or not end or len(end) > MAX_NOTICE_SECTION_MARKER
                or start == end):
            raise Error("Invalid pinned source license notice")
        normalized[member] = {
            "sha256": require_sha(pin["sha256"]),
            "section_start": start,
            "section_end": end,
        }
    return normalized


def notice_section_digest(data, start, end):
    """Hash the marked section after normalizing newlines and trailing spaces."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Error("Pinned source license notice is not valid UTF-8") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    start_at = None
    end_ats = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == start:
            if start_at is not None:
                raise Error("Pinned source license notice section start is not unique")
            start_at = index
        elif stripped == end:
            end_ats.append(index)
    ends_after = [index for index in end_ats if start_at is not None and index > start_at]
    if start_at is None or not ends_after:
        raise Error("Pinned source license notice section markers missing or changed")
    if len(ends_after) != 1:
        raise Error("Pinned source license notice section end is not unique")
    end_at = ends_after[0]
    section = "\n".join(line.rstrip() for line in lines[start_at:end_at]).strip() + "\n"
    return hashlib.sha256(section.encode("utf-8")).hexdigest()


def pinned_notice_digest(data, pin):
    if isinstance(pin, str):
        return hashlib.sha256(data).hexdigest()
    return notice_section_digest(data, pin["section_start"], pin["section_end"])


def source_bundle(name,meta,sources,output,core_commit,brew_commit,*,requirements=(),build_sources=(),notice_members=None):
    if sources["formula_sha256"]!=meta["formula_sha256"]:raise Error("Source recipe differs from plan")
    archive=output/f'{name}--{meta["pkg_version"]}.sources.tar.gz'
    if archive.exists():raise Error("Refusing to overwrite a source bundle")
    index={"schema":1,"name":name,"core_commit":core_commit,"formula_sha256":meta["formula_sha256"],
           "license":meta.get("license"),"license_requirements":list(requirements),"resources":[],"notices":[],"build_sources":[]}
    profile=sources.get('build_profile')
    if profile is not None:
        if APPROVED_BUILD_PROFILES.get(name)!=profile:raise Error('Unsupported source build profile')
        problem=profile_resources_error(profile,sources.get("resources"))
        if problem:raise Error(f"{problem}; review needed")
        index['build_profile']=profile
    with tarfile.open(archive,"x:gz") as bundle:
        recipe=Path(sources["formula_path"])
        if recipe.is_symlink() or not recipe.is_file() or digest(recipe)!=meta["formula_sha256"]:raise Error("Recipe changed during source collection")
        bundle.add(recipe,arcname=f"recipe/{name}.rb",recursive=False)
        if profile:
            variant=Path(sources['profile_recipe_path'])
            if variant.is_symlink() or not variant.is_file() or variant.read_bytes()!=variant_recipe(recipe.read_bytes(),profile):raise Error('Build profile variant differs')
            if recipe_sha256(variant.read_bytes())!=sources['recipe_sha256']:raise Error('Build profile recipe digest differs')
            bundle.add(variant,arcname=f'recipe/{profile_recipe_name(profile)}',recursive=False)
        bundle.add(ROOT/"LICENSES/Homebrew-BSD-2-Clause.txt",arcname="LICENSES/Homebrew-BSD-2-Clause.txt",recursive=False)
        building=_building_text(name,core_commit,brew_commit,requirements,profile);info=tarfile.TarInfo("BUILDING.txt");info.size=len(building);info.mode=0o644;info.mtime=0;bundle.addfile(info,io.BytesIO(building))
        for i,res in enumerate(sources["resources"]):
            path=Path(res["path"])
            if path.is_symlink() or not path.is_file() or digest(path)!=res["sha256"]:raise Error("Source archive changed")
            filename=f'{i:03d}-{_generated_basename(path.name)}';bundle.add(path,arcname=f"inputs/{filename}",recursive=False)
            index["resources"].append({"filename":f"inputs/{filename}","label":res["label"],"url":res["url"],"sha256":res["sha256"]})
            pinned=normalize_notice_members(notice_members if res["label"]=="main" else None)
            try:
                notices = archive_notices(path, MAX_JSON, MAX_SOURCE_NOTICES, deduplicate=True, extra_members=pinned)
            except Error as exc:
                if "Too many upstream license notices" in str(exc):
                    raise Error(f"{name} {res['label']}: {exc}") from exc
                raise
            # Reviewed notice members (e.g. a README carrying the only license text)
            # are pinned to their SHA-256; missing or changed text needs a new review.
            # A path may use a single * per component so a versioned directory still
            # matches. A pin may hash only the marked license section after whitespace
            # normalization; otherwise the whole member is hashed.
            for member_name,sha in pinned.items():
                matches=[(source_name,data) for source_name,data in notices if match_license_members([source_name], member_name)]
                try:
                    actual=pinned_notice_digest(matches[0][1], sha) if len(matches)==1 else None
                except Error:
                    actual=None
                expected=sha if isinstance(sha,str) else sha["sha256"]
                if actual!=require_sha(expected):
                    raise Error(f"{name}: pinned source license notice {member_name} missing or changed; review needed")
            for source_name,data in notices:
                if len(index["notices"])>=MAX_SOURCE_NOTICES:raise Error("Too many upstream license notices")
                notice_name=f"upstream-notices/{i:03d}-{len(index['notices']):03d}-{_generated_basename(source_name)}"
                info=tarfile.TarInfo(notice_name);info.size=len(data);info.mode=0o644;info.mtime=0;bundle.addfile(info,io.BytesIO(data))
                index["notices"].append({"filename":notice_name,"resource":f"inputs/{filename}","source":source_name,"sha256":hashlib.sha256(data).hexdigest()})
        if requirements:
            main_resources=[item["filename"] for item in index["resources"] if item["label"]=="main"]
            if not any(item["resource"] in main_resources for item in index["notices"]):
                raise Error(f"{name}: source-required license notice missing from main source archive")
        for i,item in enumerate(build_sources):
            path=Path(item["path"]);sha=require_sha(item["sha256"])
            if path.is_symlink() or not path.is_file() or path.stat().st_size!=item["size"] or digest(path)!=sha:raise Error("Build source changed")
            mode=item["mode"]
            if type(mode) is not int or mode not in (0o644,0o755) or path.stat().st_mode&0o7777!=mode:raise Error("Build source mode changed")
            filename=f"build-inputs/{i:03d}-{_generated_basename(path.name)}";bundle.add(path,arcname=filename,recursive=False)
            index["build_sources"].append({"filename":filename,"label":item["label"],"sha256":sha,"size":item["size"],"mode":mode})
        data=(json.dumps(index,indent=2)+"\n").encode()
        if len(data)>MAX_JSON:raise Error("Source index exceeds budget")
        info=tarfile.TarInfo("sources.json");info.size=len(data);info.mode=0o644;info.mtime=0;bundle.addfile(info,io.BytesIO(data))
    if archive.stat().st_size>2_000_000_000:raise Error("Source bundle exceeds budget")
    return archive


def _validate_source_bundle(path:Path,record:dict,config:dict)->None:
    requirements=allowed_redistribution(record,config)
    if not requirements and not record.get('build_profile'):return # Compatibility with already-built permissive candidates.
    regular={};index_data=None;total=members=0
    try:
        with tarfile.open(path,"r:*") as archive:
            for member in archive:
                members+=1
                if members>110_000:raise Error("Source bundle has too many members")
                if not _safe_archive_name(member.name) or member.name in regular:raise Error("Invalid source bundle member")
                if member.isdir():continue
                if not member.isfile():raise Error("Source bundle contains links or special files")
                total+=member.size
                if total>2_000_000_000:raise Error("Source bundle expansion exceeds budget")
                regular[member.name]=member
                if member.name=="sources.json":
                    if member.size>MAX_JSON:raise Error("Source index exceeds budget")
                    handle=archive.extractfile(member);index_data=handle.read(MAX_JSON+1) if handle else b""
            if index_data is None:raise Error("Source bundle index missing")
            index=json.loads(index_data)
            required={"schema","name","core_commit","formula_sha256","license","license_requirements","resources","notices","build_sources"}
            profile=record.get('build_profile')
            if profile:
                if APPROVED_BUILD_PROFILES.get(record['name'])!=profile:raise Error('Unsupported source build profile')
                required.add('build_profile')
            if (not isinstance(index,dict) or set(index)!=required or index["schema"]!=1
                    or index["name"]!=record["name"] or index["core_commit"]!=record["core_commit"]
                    or index["formula_sha256"]!=record["formula_sha256"] or index["license"]!=record["license"]
                    or index["license_requirements"]!=list(requirements)
                    or index.get('build_profile')!=profile):raise Error("Source bundle identity mismatch")
            resources=index["resources"];notices=index["notices"];build_sources=index["build_sources"]
            if not isinstance(resources,list) or not 0<len(resources)<=400:raise Error("Invalid source resource index")
            if not isinstance(notices,list) or not 0<len(notices)<=MAX_SOURCE_NOTICES:raise Error("Source-required license notices missing")
            if not isinstance(build_sources,list) or len(build_sources)>MAX_BUILD_SOURCE_FILES:raise Error("Invalid build source index")
            if sum(item.get("label")=="main" for item in resources if isinstance(item,dict))!=1:raise Error("Main source resource missing")
            resource_labels={}
            expected={f"recipe/{record['name']}.rb","LICENSES/Homebrew-BSD-2-Clause.txt","BUILDING.txt","sources.json"}
            def member_hash(filename,*,size=None):
                member=regular.get(filename)
                if member is None or (size is not None and member.size!=size):raise Error("Indexed source file missing")
                handle=archive.extractfile(member)
                if handle is None:raise Error("Indexed source file missing")
                value=hashlib.sha256()
                for chunk in iter(lambda:handle.read(1024*1024),b""):value.update(chunk)
                return value.hexdigest()
            if member_hash(f"recipe/{record['name']}.rb")!=record["formula_sha256"]:raise Error("Source recipe checksum mismatch")
            if profile:
                canonical=regular[f"recipe/{record['name']}.rb"]
                variant_name=f'recipe/{profile_recipe_name(profile)}'
                variant=regular.get(variant_name)
                if canonical.size>MAX_JSON or variant is None or variant.size>MAX_JSON:raise Error('Build profile variant missing or too large')
                original=archive.extractfile(canonical).read(MAX_JSON+1)
                executed=archive.extractfile(variant).read(MAX_JSON+1)
                if executed!=variant_recipe(original,profile) or recipe_sha256(executed)!=record['recipe_sha256']:raise Error('Build profile variant or recipe digest differs')
                problem=profile_resources_error(profile,resources)
                if problem:raise Error(f"Build profile source mismatch: {problem}")
                expected.add(variant_name)
            building=regular.get("BUILDING.txt")
            handle=archive.extractfile(building) if building else None
            if handle is None or handle.read(MAX_JSON+1)!=_building_text(record["name"],record["core_commit"],record["brew_commit"],requirements,profile):raise Error("Source build instructions mismatch")
            for item in resources:
                if not isinstance(item,dict) or set(item)!={"filename","label","url","sha256"}:raise Error("Invalid source resource")
                if not item["filename"].startswith("inputs/") or not _safe_archive_name(item["filename"]):raise Error("Invalid source resource path")
                if item["filename"] in expected:raise Error("Duplicate source resource")
                if member_hash(item["filename"])!=require_sha(item["sha256"]):raise Error("Source resource checksum mismatch")
                if not isinstance(item["label"],str) or not item["label"]:raise Error("Invalid source resource label")
                resource_labels[item["filename"]]=item["label"]
                expected.add(item["filename"])
            for item in build_sources:
                if not isinstance(item,dict) or set(item)!={"filename","label","sha256","size","mode"}:raise Error("Invalid build source")
                if not item["filename"].startswith("build-inputs/") or not _safe_archive_name(item["filename"]):raise Error("Invalid build source path")
                if item["filename"] in expected:raise Error("Duplicate build source")
                if type(item["size"]) is not int or item["size"]<0 or member_hash(item["filename"],size=item["size"])!=require_sha(item["sha256"]):raise Error("Build source checksum mismatch")
                if type(item["mode"]) is not int or item["mode"] not in (0o644,0o755) or regular[item["filename"]].mode!=item["mode"]:raise Error("Build source mode mismatch")
                expected.add(item["filename"])
            for item in notices:
                if not isinstance(item,dict) or set(item)!={"filename","resource","source","sha256"} or not _safe_archive_name(item["source"]):raise Error("Invalid source notice")
                if not isinstance(item["resource"],str) or item["resource"] not in resource_labels:raise Error("Invalid source notice resource")
                filename=item["filename"];member=regular.get(filename)
                if not filename.startswith("upstream-notices/") or member is None or member.size>MAX_JSON:raise Error("Invalid source notice")
                if filename in expected:raise Error("Duplicate source notice")
                handle=archive.extractfile(member);data=handle.read(MAX_JSON+1) if handle else b""
                if hashlib.sha256(data).hexdigest()!=require_sha(item["sha256"]):raise Error("Source notice checksum mismatch")
                expected.add(filename)
            if not any(resource_labels.get(item.get("resource"))=="main" for item in notices):
                raise Error("Source-required license notice missing from main source archive")
            if set(regular)!=expected:raise Error("Unexpected source bundle files")
    except (tarfile.TarError,json.JSONDecodeError,EOFError) as exc:raise Error("Invalid source bundle") from exc


def extract_bottle_metadata(details:dict, tag:str)->tuple[str,str]:
    bottle=next(iter(details.values()))["bottle"]
    tag_data=bottle["tags"][tag]
    return tag_data["sha256"], str(bottle["cellar"]).lstrip(":")


def _free_scratch(work:Path,*paths:Path)->None:
    """Remove one finished package's scratch space. Best effort: it never fails a build.

    A root with several source builds otherwise keeps every package's Homebrew
    cache, its collected build sources and a second copy of its bottle until
    the job ends, on a runner with about 14 GB free. Only paths inside
    ``work`` are removed, and only after that package is done with them.
    """
    def retry(function,path,_error):
        # Go's module cache is read-only, so make the entry writable and try once more.
        try:os.chmod(os.path.dirname(path),0o700);os.chmod(path,0o700);function(path)
        except OSError:pass
    handler={"onexc":retry} if sys.version_info>=(3,12) else {"onerror":retry}
    for path in paths:
        try:
            if work not in path.parents or path.is_symlink():continue
            if path.is_dir():shutil.rmtree(path,**handler)
            elif path.exists():path.unlink()
        except Exception:pass


def install_binary(name,meta,*,local=None,sha=None,as_dependency=True):
    req={"mode":"install","name":name,"pkg_version":meta["pkg_version"],"formula_sha256":meta["formula_sha256"],"as_dependency":as_dependency,"target":str(local.resolve()) if local else f"homebrew/core/{name}"}
    if local:req["sha256"]=sha
    native(req,capture=False,ci=True)


def build(root:str,output:Path)->None:
    require_ci_mac();_write_github_output(held="false",repeatable_hold="false");config=load_config();allowed=read_json(ROOT/"policy/targets.json")["formulae"]
    if root not in allowed:raise Error("Root is not in reviewed target list")
    if output.exists():raise Error("Build output must be fresh")
    output.mkdir(parents=True);registry_commit=sync_registry();records=registry();inspector=lambda batch:native({"mode":"inspect","names":batch},ci=True)
    plan=Planner(inspector,records,build=True,max_nodes=config["max_graph_nodes"],blocked=source_build_blocklist(config),holds=config["source_build_holds"]).make([root])
    excluded=blocked_toolchain_source(plan, config["blocked_source_builds"])
    if excluded:raise Error(f'Source build excluded by policy: {excluded}')
    transient=transient_builds(plan)
    to_build=[n for n in plan["order"] if plan["nodes"][n]["provider"]=="build"]
    if len(to_build)>config["max_source_builds"]:raise Error("Source build budget exceeded")
    _maybe_raise_prior_hold(root, plan, records, config)
    renewal_log=[]
    license_requirements={name:allowed_redistribution(plan["nodes"][name],config,log=renewal_log) for name in to_build}
    core_commit=require_sha(os.environ["INTELBREW_CORE_COMMIT"],git=True);workflow_commit=require_sha(os.environ["GITHUB_SHA"],git=True)
    manifest={"schema":1,"root":root,"core_commit":core_commit,"brew_commit":config["brew_commit"],"workflow_commit":workflow_commit,"registry_commit":registry_commit,"plan":plan,"packages":[],"verified":False}
    if not to_build:
        write_json_new(output/"manifest.json",manifest)
        validate_candidate(output,expected_root=root,verified=False)
        return
    # Bootstrap only for nonempty builds, before expensive compilation. A no-op
    # must not depend on RubyGems being reachable.
    tooling_env=brew_env(ci=True);tooling_env.update(BUNDLE_RETRY="3",BUNDLE_TIMEOUT="30")
    run(["bash",str(ROOT/"scripts/retry-fetch.sh"),"brew","install-bundler-gems","--add-groups=bottle"],capture=False,env=tooling_env)
    # Pinned Subversion exports shell out to `svn`. If the formula does not
    # declare subversion as a planned bottle install, bootstrap the official
    # bottle now. Skip when the plan will install it first (avoids a later
    # same-version reinstall refusal).
    if any(plan["nodes"][name].get("pinned_svn_source") is True for name in to_build):
        svn_provider=plan["nodes"].get("subversion",{}).get("provider")
        if not shutil.which("svn") and svn_provider not in {"official","personal","installed","build"}:
            run(["bash",str(ROOT/"scripts/retry-fetch.sh"),"brew","install","--force-bottle","--no-ask","homebrew/core/subversion"],capture=False,env=tooling_env)
    work=Path(tempfile.mkdtemp(prefix="intelbrew-build-",dir=os.environ["RUNNER_TEMP"]))
    package_caches={};source_sets={}
    for name in plan["order"]:
        meta=plan["nodes"][name]
        if meta["provider"]=="official":install_binary(name,meta,as_dependency=name!=root);continue
        if meta["provider"]=="personal":
            rec=records[name];path=work/rec["sha256"]/rec["filename"];download(artifact_url(config["repository"],rec),path,rec["sha256"],rec["size"]);attest(path,config["repository"],rec["workflow_commit"]);check_bottle(path,rec);install_binary(name,meta,local=path,sha=rec["sha256"],as_dependency=name!=root);_free_scratch(work,path.parent);continue
        if meta["provider"]!="build":raise Error("Unexpected CI package provider")
        caches,sources=_prepare_source_sets([name],work,records=records,config=config)
        package_caches.update(caches);source_sets.update(sources)
        sources=source_sets[name];cache=package_caches[name];env=_build_env(cache)
        if name in transient:print(f"intelbrew CI: {name} is only needed to compile published packages; building from source without a bottle",flush=True)
        profile=config.get('build_profiles',{}).get(name) if name not in transient else None
        scope=prepare_build_profile(name,sources,work/f'{name}-profile',profile) if profile else nullcontext(sources)
        with scope as sources:
            if profile==OPENJDK_INTEL_BOOT_JDK_26:sources=_profile_sources(name,sources,cache)
            _prefetch_build_inputs(name, env)
            try:
                with _hide_undeclared_kegs(name,plan,env):
                    run(_brew_install_args(name,transient),capture=True,echo=True,env=env)
            except Error as exc:
                _maybe_convert_repeatable_hold(root, plan, records, config, str(exc))
                raise
        scratch=[work/f"{name}-cache",work/f"{name}-previous-sources",work/f"{name}-source-seeds"]
        if name in transient:_free_scratch(work,*scratch);continue
        context=native({"mode":"build-context"},ci=True,cache=cache)
        collected=collect_build_sources(context,work/f"{name}-build-sources")
        source_path=source_bundle(name,meta,sources,output,core_commit,config["brew_commit"],
                                  requirements=license_requirements[name],build_sources=collected["files"],
                                  notice_members=config.get("source_license_notice_members",{}).get(name))
        bw=work/name;bw.mkdir();run(["brew","bottle",*BOTTLE_OPTIONS,f"homebrew/core/{name}"],capture=False,env=env,cwd=bw)
        files=list(bw.glob("*.sequoia.bottle*.tar.gz"));js=list(bw.glob("*.bottle.json"))
        if len(files)!=1 or len(js)!=1:raise Error("Expected one Sequoia bottle and JSON")
        details=read_json(js[0]);bottle_sha,bottle_cellar=extract_bottle_metadata(details,"sequoia");filename=basename(files[0].name);target=output/filename;shutil.copyfile(files[0],target)
        if digest(target)!=bottle_sha:raise Error("Bottle checksum mismatch")
        rec={"schema":1,"name":name,"version":meta["version"],"revision":meta["revision"],"version_scheme":meta["version_scheme"],"pkg_version":meta["pkg_version"],"formula_sha256":meta["formula_sha256"],"recipe_sha256":sources["recipe_sha256"],"core_commit":core_commit,"brew_commit":config["brew_commit"],"tag":"sequoia","arch":"x86_64","cellar":bottle_cellar,"filename":filename,"sha256":digest(target),"size":target.stat().st_size,"license":meta["license"],"runtime_dependencies":[{"name":d,"pkg_version":plan["nodes"][d]["pkg_version"],"formula_sha256":plan["nodes"][d]["formula_sha256"]} for d in runtime_closure(name,plan["nodes"])],"source":{"filename":source_path.name,"sha256":digest(source_path),"size":source_path.stat().st_size},"release":None,"workflow_commit":workflow_commit,"run_id":os.environ["GITHUB_RUN_ID"]}
        if profile:rec['build_profile']=profile
        check_bottle(target,rec);manifest["packages"].append(rec)
        # The bottle and its source bundle are in the output directory now.
        _free_scratch(work,*scratch,work/f"{name}-build-sources",bw)
    write_json_new(output/"manifest.json",manifest);validate_candidate(output,expected_root=root,verified=False)


def validate_candidate(directory:Path,*,expected_root:str,verified=None)->dict:
    if directory.is_symlink() or not directory.is_dir():raise Error("Candidate directory invalid")
    config=load_config()
    if sum(p.stat().st_size for p in directory.iterdir() if p.is_file())>config["max_candidate_bytes"]:raise Error("Candidate exceeds transfer budget")
    manifest=read_json(directory/"manifest.json")
    required={"schema","root","core_commit","brew_commit","workflow_commit","plan","packages","verified"}
    keys=set(manifest) if isinstance(manifest,dict) else set()
    if not isinstance(manifest,dict) or keys not in (required,required|{"registry_commit"}) or manifest["schema"]!=1 or manifest["root"]!=expected_root:raise Error("Unexpected candidate manifest")
    for key in ("core_commit","brew_commit","workflow_commit"):require_sha(manifest[key],git=True)
    if "registry_commit" in manifest:require_sha(manifest["registry_commit"],git=True)
    if type(manifest["verified"]) is not bool or (verified is not None and manifest["verified"] is not verified):raise Error("Candidate verification state invalid")
    if not isinstance(manifest["packages"],list) or len(manifest["packages"])>60:raise Error("Invalid candidate count")
    allowed_files={"manifest.json"};names=set()
    for rec in manifest["packages"]:
        validate_record(rec,published=False)
        if rec["name"] in names:raise Error("Duplicate candidate formula")
        names.add(rec["name"])
        for key in ("core_commit","brew_commit","workflow_commit"):
            if rec[key]!=manifest[key]:raise Error("Candidate provenance mismatch")
        notices=config.get("required_license_notices",{}).get(rec["name"],{})
        check_bottle(directory/rec["filename"],rec,license_notices=notices);src=rec["source"];sp=directory/src["filename"]
        if sp.is_symlink() or not sp.is_file() or sp.stat().st_size!=src["size"] or digest(sp)!=src["sha256"]:raise Error("Source bundle missing/corrupt")
        _validate_source_bundle(sp,rec,config)
        allowed_files.update((rec["filename"],src["filename"]))
    if {p.name for p in directory.iterdir()}!=allowed_files:raise Error("Unexpected candidate files")
    return manifest


def verify(root:str,candidate:Path,output:Path)->None:
    require_ci_mac();config=load_config();manifest=validate_candidate(candidate,expected_root=root,verified=False)
    if manifest["workflow_commit"]!=os.environ["GITHUB_SHA"] or manifest["core_commit"]!=os.environ["INTELBREW_CORE_COMMIT"]:raise Error("Candidate provenance mismatch")
    if output.exists():raise Error("Verification output must be new")
    output.mkdir(parents=True)
    if manifest.get("registry_commit"):sync_registry(manifest["registry_commit"])
    if manifest["packages"]:
        native({"mode":"guard-test"},ci=True);plan=manifest["plan"]
        independent=Planner(lambda batch:native({"mode":"inspect","names":batch},ci=True),registry(),build=True,max_nodes=config["max_graph_nodes"],blocked=source_build_blocklist(config),holds=config["source_build_holds"]).make([root])
        if plan!=independent:raise Error("Independent plan differs")
        transient=transient_builds(plan)
        local={r["name"]:r for r in manifest["packages"]};expected={n for n in plan["order"] if plan["nodes"][n]["provider"]=="build" and n not in transient}
        if expected!=set(local):raise Error("Candidate package set differs")
        current=native({"mode":"inspect","names":plan["order"]},ci=True);records=registry()
        for name in plan["order"]:
            meta=plan["nodes"][name]
            if current[name]["formula_sha256"]!=meta["formula_sha256"] or current[name]["pkg_version"]!=meta["pkg_version"]:raise Error("Independent metadata differs")
            if name in transient:continue
            if name in local:
                rec=local[name];allowed_redistribution(meta,config);install_binary(name,meta,local=candidate/rec["filename"],sha=rec["sha256"],as_dependency=name!=root)
            elif meta["provider"]=="personal":
                rec=records[name];cache=output.parent/("verify-cache-"+root)/rec["sha256"]/rec["filename"];download(artifact_url(config["repository"],rec),cache,rec["sha256"],rec["size"]);attest(cache,config["repository"],rec["workflow_commit"]);check_bottle(cache,rec);install_binary(name,meta,local=cache,sha=rec["sha256"],as_dependency=name!=root)
            else:install_binary(name,meta,as_dependency=name!=root)
        tooling_env=brew_env(ci=True);tooling_env.update(BUNDLE_RETRY="3",BUNDLE_TIMEOUT="30")
        run(["bash",str(ROOT/"scripts/retry-fetch.sh"),"brew","install-bundler-gems","--add-groups=formula_test"],capture=False,env=tooling_env)
        for name in local:
            receipt=native({"mode":"receipt","name":name},ci=True)
            if receipt["tap"]!="homebrew/core" or not receipt["poured_from_bottle"]:raise Error("Core bottle verification failed")
            run(["brew","linkage","--test",f"homebrew/core/{name}"],capture=False,env=brew_env(ci=True))
            run(["brew","test",f"homebrew/core/{name}"],capture=False,env=formula_test_env(ci=True))
    for rec in manifest["packages"]:
        for filename in (rec["filename"],rec["source"]["filename"]):shutil.copyfile(candidate/filename,output/filename)
    out=copy.deepcopy(manifest);out["verified"]=True;write_json_new(output/"manifest.json",out);validate_candidate(output,expected_root=root,verified=True)


def main()->int:
    parser=argparse.ArgumentParser();parser.add_argument("command",choices=("build","verify","validate"));parser.add_argument("--root",required=True);parser.add_argument("--output",type=Path);parser.add_argument("--candidate",type=Path);args=parser.parse_args()
    try:
        root=canonical_name(args.root)
        if args.command=="build":build(root,args.output.resolve())
        elif args.command=="verify":verify(root,args.candidate.resolve(),args.output.resolve())
        else:
            m=validate_candidate(args.candidate.resolve(),expected_root=root,verified=True)
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"],"a") as h:h.write(f'has_bottles={str(bool(m["packages"])).lower()}\n')
            print(json.dumps({"has_bottles":bool(m["packages"]),"root":root}))
        return 0
    except RepeatableHold as exc:
        print(f"intelbrew CI: {exc}",file=sys.stderr);_write_github_output(held="true",repeatable_hold="true");_notice(str(exc));return 0
    except (Error,OSError,KeyError,TypeError,ValueError,AttributeError) as exc:
        print(f"intelbrew CI: {exc}",file=sys.stderr);return 1

if __name__=="__main__":raise SystemExit(main())
