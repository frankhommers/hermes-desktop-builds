#!/usr/bin/env python3
"""Fetch pinned source, apply audited source patches, verify and natively launch it."""
import argparse
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile

from common import provision_pnpm, ROOT, WORK, OUT, load_pin, release_version, archive_name, clean_environment, run, gate_test_report, source_desktop_version
from common import private_short_root, full_suite_environment, hermes_test_runtime
from package import digest, native_inventory, inventory, make_archive, unpack_archive
from macos_signing import verify_bundle, verify_extracted
from source_patches import apply_patches, verify_source_state


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',action='store_true',help='Run a new isolated native build')
    parser.add_argument('--expected-platform',choices=['darwin','win32','linux'])
    parser.add_argument('--expected-arch',choices=['arm64','x64'])
    args=parser.parse_args()
    if not args.run:parser.print_help();return
    if sys.version_info < (3,11):raise RuntimeError('Python >=3.11 required (build host only)')
    pin=load_pin(); version=release_version(pin)
    target=sys.platform
    arch={'aarch64':'arm64','arm64':'arm64','x86_64':'x64','AMD64':'x64'}.get(platform.machine())
    if target not in ('darwin','win32','linux') or not arch:raise RuntimeError('Unsupported native build host')
    if args.expected_platform and args.expected_platform!=target:raise RuntimeError('Unexpected runner OS')
    if args.expected_arch and args.expected_arch!=arch:raise RuntimeError('Unexpected runner architecture')
    label=f'{target}-{arch}'
    out=OUT/label;logs=out/'logs';logs.mkdir(parents=True,exist_ok=True)
    env=clean_environment(WORK,pin)
    if target=='darwin':
        env['HERMES_DESKTOP_DISTRIBUTION']='frankhommers-homebrew'
        env['HERMES_DESKTOP_DISTRIBUTION_VERSION']=version
    # Upstream (v0.22+) installs JS with the pnpm pinned in pm/lock.json and refuses npm.
    node=shutil.which('node');git=shutil.which('git')
    if not all((node,git)):raise RuntimeError('Node and Git are required')
    def cmd(name,command,cwd=ROOT,allow_failure=False,run_env=None):return run(name,command,cwd,run_env or env,logs,allow_failure)
    hostnode=subprocess.check_output([node,'-p','process.platform+" "+process.arch+" "+process.versions.node'],env=env,text=True).strip()
    if hostnode!=f'{target} {arch} {pin["node"]}':raise RuntimeError(f'Expected pinned native Node, got {hostnode}')
    print('Native build:',hostnode,flush=True)
    src=WORK/'src'
    if src.exists():raise RuntimeError('Refusing to reuse a source tree: use a new checkout/workspace')
    src.mkdir()
    cmd('git-init',[git,'init','--initial-branch=build-source',str(src)])
    cmd('git-fetch',[git,'-c','core.autocrlf=false','fetch','--depth=1','--no-tags',f'https://github.com/{pin["repository"]}.git',pin['commit']],src)
    cmd('git-checkout',[git,'-c','core.autocrlf=false','checkout','--detach','FETCH_HEAD'],src)
    sha=subprocess.check_output([git,'rev-parse','HEAD'],cwd=src,env=env,text=True).strip()
    if sha!=pin['commit']:raise RuntimeError('Fetched commit does not match pin')
    desktop=src/'apps/desktop';pkg=json.loads((desktop/'package.json').read_text())
    if source_desktop_version(pkg,pin)!=pin['version']:raise RuntimeError('Upstream version does not match pin')
    pnpm=provision_pnpm(src,label,WORK/'tools/pnpm')
    env['PATH']=str(pnpm.parent)+os.pathsep+env['PATH']
    pinned_pnpm=json.loads((src/'pm/lock.json').read_text())['packages']['pnpm']['version']
    host_pnpm=subprocess.check_output([str(pnpm),'--version'],cwd=src,env=env,text=True).strip()
    if host_pnpm!=pinned_pnpm:raise RuntimeError(f'Expected upstream-pinned pnpm {pinned_pnpm}, got {host_pnpm}')
    pnpm=str(pnpm)
    electron_version=pkg['devDependencies']['electron']
    # Upstream injects the release version at build time (package.json is 0.0.0).
    env['HERMES_PAYLOAD_VERSION']=pin['version']
    # Test-only interpreter: keeps vitest's globalSetup from provisioning a Python runtime.
    env['HERMES_PYTHON']=sys.executable
    source_patch=apply_patches(src,pin,env=env)
    (logs/'source-patch.json').write_text(json.dumps(source_patch,indent=2)+'\n')
    # Upstream's locked installer: frozen pnpm lockfile, reviewed allowBuilds only, then the
    # lock-pinned Electron runtime (scripts/build/electron-runtime.mjs). tests-js is required
    # because the desktop typecheck (tsconfig.e2e.json) includes tests-js/scripts, and
    # apps/bootstrap-installer because v1.0's renderer typecheck covers wing.test.tsx, which
    # imports the installer's Wing component. Only typechecked; nothing from it is packaged.
    cmd('pnpm-install',[node,str(src/'scripts/build/node-deps.mjs'),'--source',str(src),'--workspace','apps/desktop','--workspace','tests-js','--workspace','apps/bootstrap-installer'],src)
    env['DESKTOP_SIGNING_TEST_SOURCE']=str(src)
    cmd('mac-signing-api-unit-tests',[node,'--test',str(ROOT/'tests/macos-signing-api.test.mjs')])
    env.pop('DESKTOP_SIGNING_TEST_SOURCE')
    installer=subprocess.check_output([node,'-p',"require.resolve('electron/install.js')"],cwd=desktop,env=env,text=True).strip()
    cmd('typecheck',[pnpm,'run','typecheck'],desktop)
    # Full patched upstream suite on Linux; UI/startup/packaging tests on every host.
    gate=None
    reporter=['--reporter='+str(ROOT/'scripts/completion-reporter.mjs')]
    targeted=['electron/first-run-setup-main-process.test.ts','electron/first-run-setup-gate.test.ts',
              'electron/primary-backend-startup.test.ts','src/components/desktop-install-overlay.test.tsx',
              'src/app/chat/sidebar/fleet-rail.test.ts','src/app/chat/sidebar/profile-rail-fleet.test.tsx',
              'src/app/chat/sidebar/fleet-rail-community.test.ts','electron/community-homebrew-update.test.ts',
              'src/store/voice-prefs.test.ts','src/lib/version-status.test.ts',
              'scripts/write-build-stamp.test.mjs',
              'src/app/chat/sidebar/connection-switcher.test.tsx','src/app/settings/connections-registry.test.tsx',
              'scripts/stage-native-deps.test.mjs','scripts/before-pack.test.mjs']
    # This upstream SSH suite exercises POSIX ControlMaster socket semantics and
    # contains POSIX path assertions. Our patch changes only the non-Windows
    # default control directory; keep testing it on both native POSIX hosts.
    if target!='win32':
        targeted.append('electron/ssh-connection.test.ts')
    env['DESKTOP_TEST_RECEIPT']=str(logs/'targeted-completion.json')
    rc=cmd('targeted-tests',[pnpm,'exec','vitest','run','--maxWorkers=2','--reporter=default','--reporter=json','--outputFile.json='+str(logs/'targeted.json')]+reporter+targeted,desktop,True)
    data=json.loads((logs/'targeted.json').read_text());data['runCompletion']=json.loads((logs/'targeted-completion.json').read_text())
    targeted_gate=gate_test_report(data,pin,rc,target)
    env.pop('DESKTOP_TEST_RECEIPT')
    (logs/'targeted-gate.json').write_text(json.dumps(targeted_gate,indent=2)+'\n')
    print('TARGETED SUITE:',json.dumps(targeted_gate),flush=True)
    cmd('build',[pnpm,'run','build'],desktop)
    # electron-builder 27 exports no ./package.json or ./cli.js; use the lock-pinned package dir.
    builder=str((desktop/'node_modules/electron-builder').resolve()/'cli.js')
    if not Path(builder).is_file():raise RuntimeError('Cannot locate the lock-pinned electron-builder CLI')
    pack=WORK/'packed'
    staged_count=0
    buildargs=[node,builder,{'darwin':'--mac','win32':'--win','linux':'--linux'}[target],'--dir','--'+arch,'--publish','never','--config','electron-builder.config.cjs',
             '-c.extraMetadata.version='+pin['version'],'-c.electronDist='+str(Path(installer).parent/'dist'),
             '-c.forceCodeSigning=false','-c.directories.output='+str(pack)]
    if target=='darwin':
        # Delay outer signing until all resources exist. Sign staged native bytes only
        # after upstream beforePack re-stages them, BEFORE ASAR hashes are computed.
        buildargs+=['-c.mac.sign=null','-c.beforePack='+str(ROOT/'scripts/before-pack-macos.mjs')]
        env['DESKTOP_BUILD_PYTHON']=sys.executable
        env['DESKTOP_BUILD_LOGS']=str(logs)
    cmd('electron-builder',buildargs,desktop)
    env.pop('DESKTOP_BUILD_PYTHON',None)
    env.pop('DESKTOP_BUILD_LOGS',None)
    dirname={'darwin':'mac-arm64' if arch=='arm64' else 'mac','win32':'win-unpacked','linux':'linux-unpacked'}[target]
    original=pack/dirname/('Hermes.app' if target=='darwin' else '')
    bundle=WORK/'bundle'/('Hermes.app' if target=='darwin' else 'Hermes')
    bundle.parent.mkdir(exist_ok=True)
    shutil.move(str(original),str(bundle))
    resources=bundle/'Contents/Resources' if target=='darwin' else bundle/'resources'
    shutil.copyfile(src/'LICENSE',resources/'LICENSE.hermes.txt')
    electron_dist=Path(installer).parent/'dist'
    shutil.copyfile(electron_dist/'LICENSE',resources/'LICENSE.electron.txt')
    shutil.copyfile(electron_dist/'LICENSES.chromium.html',resources/'LICENSES.chromium.html')
    # Preserve available license/notice files for bundled and build-time npm dependencies.
    license_dir=resources/'ThirdPartyLicenses'
    for i,modules in enumerate((src/'node_modules',desktop/'node_modules')):
        for p in modules.rglob('*'):
            if p.is_file() and not p.is_symlink() and p.name.lower().split('.')[0] in ('license','licence','notice','copying'):
                dest=license_dir/str(i)/p.relative_to(modules);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(p,dest)
    if target=='darwin':
        info=plistlib.loads((bundle/'Contents/Info.plist').read_bytes())
        if info['CFBundleExecutable']!='Hermes' or info['CFBundleIdentifier']!='com.nousresearch.hermes':raise RuntimeError('Wrong Mac bundle identity')
        cmd('mac-final-sign',[node,str(ROOT/'scripts/sign-macos.mjs'),str(src),str(bundle)],desktop)
        staged_count=json.loads((logs/'mac-staged-native-count.json').read_text())['count']
        if verify_bundle(bundle,arch,cmd,'mac-bundle-verify')!=staged_count:raise RuntimeError('Mac native signing count mismatch')
    natives=native_inventory(bundle,target,arch)
    (logs/'native-binaries.json').write_text(json.dumps(natives,indent=2)+'\n')
    cmd('inspect',[node,str(ROOT/'scripts/inspect.mjs'),str(src),str(resources),target,arch,str(logs)],ROOT)
    archive=out/archive_name(version,target,arch)
    make_archive(bundle,archive)
    extracted=WORK/'extracted'
    unpack_archive(archive,extracted)
    if inventory(bundle)!=inventory(extracted/bundle.name):raise RuntimeError('Archive roundtrip changed file bytes/modes/symlinks')
    # Launch the extracted distribution, not the unarchived build tree.
    binary=extracted/bundle.name/('Contents/MacOS/Hermes' if target=='darwin' else 'Hermes.exe' if target=='win32' else 'Hermes')
    smoke_env=clean_environment(WORK/'smoke',pin)
    smoke_env.pop('GITHUB_SHA',None);smoke_env.pop('GITHUB_REF_NAME',None)
    if target=='linux' and os.environ.get('GITHUB_ACTIONS')=='true':
        # Chromium's singleton Unix socket must fit sun_path (108 bytes).
        # GitHub's doubled repo checkout path can exceed it even in a fresh home.
        short_tmp=tempfile.mkdtemp(prefix='hs-',dir=os.environ['RUNNER_TEMP'])
        smoke_env.update({name:short_tmp for name in ('TMPDIR','TMP','TEMP')})
        print('Private short Linux smoke temp:',short_tmp,flush=True)
    command=[node,str(ROOT/'scripts/smoke.mjs'),str(src),str(binary),str(WORK/'smoke/h'),str(logs)]
    if target=='linux' and shutil.which('strace'):
        command=[shutil.which('strace'),'-f','-e','trace=process,network,%file','-s','200','-o',str(logs/'native-strace.log')]+command
    if target=='linux':
        command=['xvfb-run','-a',*command]
    try:
        run('native-smoke',command,ROOT,smoke_env,logs)
    finally:
        runtime_logs=WORK/'smoke/h/.hermes/logs'
        for name in ('desktop.log','gui.log'):
            p=runtime_logs/name
            if p.is_file():shutil.copyfile(p,logs/('runtime-'+name))
    if target=='linux':
        report=logs/'vitest.json'
        # Upstream's own contract (js-tests.yml via setup-pm): the PM test-environment
        # interpreter plus real uv on PATH. Packaging-only inputs stay out, and HOME/TMPDIR
        # are short and private: Linux AF_UNIX paths stop at 108 bytes, and GitHub's
        # doubled checkout path pushes nested test sockets past it.
        suite_root=private_short_root()
        try:
            test_env=full_suite_environment(env,suite_root)
            test_env['DESKTOP_TEST_RECEIPT']=str(logs/'full-completion.json')
            test_env=hermes_test_runtime(src,test_env,suite_root,logs,sys.executable)
            print('Private short Linux test root:',suite_root,flush=True)
            rc=cmd('upstream-full-tests',[pnpm,'exec','vitest','run','--maxWorkers=4','--reporter=default','--reporter=json','--outputFile.json='+str(report)]+reporter,desktop,True,test_env)
        finally:
            shutil.rmtree(suite_root,ignore_errors=True)
        data=json.loads(report.read_text());data['runCompletion']=json.loads((logs/'full-completion.json').read_text())
        gate=gate_test_report(data,pin,rc)
        (logs/'test-gate.json').write_text(json.dumps(gate,indent=2)+'\n')
        print('FULL SUITE (exceptions are explicit):',json.dumps(gate),flush=True)
    env.pop('DESKTOP_TEST_RECEIPT',None)
    mac_signing=None
    if target=='darwin':
        mac_signing=verify_extracted(extracted/bundle.name,arch,staged_count,cmd,logs)
        if inventory(bundle)!=inventory(extracted/bundle.name):raise RuntimeError('Mac negative tests did not restore exact bundle')
    verify_source_state(src,pin,source_patch,env=env)
    manifest={'version':version,'upstream':pin,'platform':target,'arch':arch,'electron':electron_version,
              'archive':archive.name,'sha256':digest(archive),'bytes':archive.stat().st_size,
              'sourceClean':False,'sourceVerified':True,'sourcePatch':source_patch,
              'archiveRoundtrip':True,'nativeSmoke':json.loads((logs/'smoke.json').read_text()),
              'fullSuite':gate,'targetedSuite':targeted_gate,'macSigning':mac_signing,
              'signing':'Ad-hoc signed; no Developer ID or Apple notarization' if target=='darwin' else 'No Authenticode/signing',
              'limitations':['No real remote credentials/login/chat tested','Not Apple-notarized; Gatekeeper rejects ad-hoc publisher trust','No Finder Open Anyway or SmartScreen acceptance test','No microphone/camera/screen/TCC end-to-end test','Native full UI suite runs on Linux only']}
    (out/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (out/'SHA256SUMS').write_text(manifest['sha256']+'  '+archive.name+'\n')
    print('VERIFIED DISTRIBUTION:',json.dumps(manifest),flush=True)

if __name__=='__main__':main()
