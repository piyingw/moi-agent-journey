"""Stable stdlib-only MOI WorkItem launcher for immutable Catalog case packages."""
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import TemporaryDirectory
import zipfile
from .process_control import JOURNAL_ENV, record, stop

RUNTIME_ROOT = Path('/opt/moi-journey-runtime')
SYSTEM_ENV = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'TMP', 'TEMP', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
JSON_LIMIT = 65536
PACKAGE_LIMIT = 128 * 1024 * 1024
EXPANDED_LIMIT = 512 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{64}')
IDENT = re.compile(r'[A-Za-z0-9_-]{1,128}')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def required_sandbox_seconds(case_seconds):
    if type(case_seconds) is not int or case_seconds <= 0:
        raise ValueError('invalid_case_timeout')
    return case_seconds + 600


def read_file(catalog, reference, limit):
    if (not isinstance(reference, dict) or not IDENT.fullmatch(str(reference.get('file_id', '')))
            or not SHA.fullmatch(str(reference.get('sha256', '')))):
        raise ValueError('catalog_reference_invalid')
    with closing(catalog.download_workspace_file(reference['file_id'])) as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit or hashlib.sha256(payload).hexdigest() != reference['sha256']:
        raise ValueError('catalog_file_digest_mismatch')
    return payload


def verified_runtime(expected):
    root = RUNTIME_ROOT.resolve()
    manifest = json.loads((root / '.runtime/runtime.json').read_text())
    if (manifest.get('source_kind') != 'committed' or manifest.get('runtime_contract') != expected
            or digest(manifest.get('contract')) != expected
            or digest(manifest.get('files')) != manifest.get('runtime_source_sha256')):
        raise ValueError('worker_runtime_mismatch')
    for name, checksum in manifest['files'].items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            raise ValueError('worker_runtime_changed')
    python = root / '.venv/journey/bin/python3'
    if not python.is_file():
        raise ValueError('worker_python_missing')
    return manifest, python


def release_reference(value):
    expected = {'file_id', 'sha256', 'release_id', 'source_commit', 'source_sha256', 'runtime_contract'}
    if (not isinstance(value, dict) or set(value) != expected
            or not IDENT.fullmatch(str(value['file_id'])) or not IDENT.fullmatch(str(value['release_id']))
            or not re.fullmatch(r'[0-9a-f]{40}', str(value['source_commit']))
            or any(not SHA.fullmatch(str(value[k])) for k in ('sha256', 'source_sha256', 'runtime_contract'))):
        raise ValueError('case_release_reference_invalid')
    return value


def read_batch(catalog, reference, input):
    batch = json.loads(read_file(catalog, reference, JSON_LIMIT))
    config = input['config']
    if (not isinstance(batch, dict) or batch.get('schema_version') != 1
            or not IDENT.fullmatch(str(batch.get('suite_id', '')))
            or batch.get('host_workspace_id') != input['host_workspace_id']
            or batch.get('execution') != config['execution'] or digest(batch.get('target')) != config.get('target_sha256')
            or batch.get('credentials') != input['credentials']
            or batch.get('report_volume_id') != input['report_volume_id']
            or len(config['cases']) != 1 or config['cases'][0] not in batch.get('cases', [])):
        raise ValueError('batch_binding_mismatch')
    if batch['suite_id'] != 'j2-native-' + digest({k: v for k, v in batch.items() if k != 'suite_id'})[:24]:
        raise ValueError('batch_content_changed')
    version = batch.get('target_version')
    if (not isinstance(version, dict) or set(version) != {'version', 'git_commit'}
            or any(not isinstance(v, str) or not v for v in version.values())):
        raise ValueError('batch_target_version_required')
    release = release_reference(batch.get('case_release'))
    if release['runtime_contract'] != input['runtime_contract']:
        raise ValueError('case_release_runtime_incompatible')
    return batch


def unpack_release(payload, reference, destination):
    destination = Path(destination).resolve()
    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
        entries = bundle.infolist()
        names = [item.filename for item in entries]
        if (len(names) != len(set(names)) or len(names) > 10000
                or sum(item.file_size for item in entries) > EXPANDED_LIMIT):
            raise ValueError('case_package_limits_exceeded')
        for item in entries:
            path = Path(item.filename)
            if (path.is_absolute() or '..' in path.parts or '\\' in item.filename or item.is_dir()
                    or not (destination / path).resolve().is_relative_to(destination)
                    or (item.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError('unsafe_case_package_member')
        manifest = json.loads(bundle.read('.release/case-release.json'))
        if (manifest.get('schema_version') != 1 or manifest.get('source_kind') != 'committed'
                or any(manifest.get(k) != reference[k] for k in
                       ('release_id', 'source_commit', 'source_sha256', 'runtime_contract'))
                or digest(manifest.get('files')) != reference['source_sha256']):
            raise ValueError('case_release_manifest_mismatch')
        files = manifest['files']
        if set(names) != set(files) | {'.release/case-release.json'}:
            raise ValueError('case_package_inventory_mismatch')
        for name, checksum in files.items():
            data = bundle.read(name)
            if hashlib.sha256(data).hexdigest() != checksum:
                raise ValueError('case_package_source_changed')
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return manifest


def credential_values(catalog, reference, config):
    if os.getpid() != 1:
        raise ValueError('native_credentials_require_pid_namespace')
    private = json.loads(read_file(catalog, reference, JSON_LIMIT))
    target = config['target']
    if (not isinstance(private, dict) or set(private) != {'environment', 'base_url', 'workspace_id', 'values'}
            or any(private[k] != target[k] for k in ('environment', 'base_url', 'workspace_id'))):
        raise ValueError('native_credential_target_mismatch')
    required = {target['pat_env'], *target['bindings'].values()}
    values = private['values']
    if (not isinstance(values, dict) or set(values) != required
            or any(not isinstance(v, str) or not v or '\0' in v for v in values.values())):
        raise ValueError('native_credential_values_invalid')
    return values


def run_process(command, directory, env, timeout):
    log = os.open(directory / 'private-runner.log', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(log, 'wb') as output:
        process = subprocess.Popen(command, cwd=directory, env=env, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        record(process, env.get(JOURNAL_ENV))
        try:
            return {'exit_code': process.wait(timeout=timeout), 'timed_out': False}
        except BaseException as error:
            timed_out = isinstance(error, subprocess.TimeoutExpired)
            exit_code = stop(process, 20, env.get(JOURNAL_ENV))
            if not timed_out:
                raise
            return {'exit_code': exit_code, 'timed_out': True}


def put_archive(catalog, volume_id, filename, payload):
    checksum = hashlib.sha256(payload).hexdigest()
    ident = catalog.upload_bytes(filename, payload).file_id
    if not ident:
        raise RuntimeError('native_archive_file_id_missing')
    catalog.create_file(volume_id, ident)
    read_file(catalog, {'file_id': ident, 'sha256': checksum}, PACKAGE_LIMIT)
    return {'file_id': ident, 'sha256': checksum}


def redact(value, secrets):
    if isinstance(value, dict):
        return {key: redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, '[REDACTED]')
    return value


def handle(workspace_id, sdk, input):
    if workspace_id != input['host_workspace_id']:
        raise ValueError('native_host_workspace_mismatch')
    runtime, python = verified_runtime(input['runtime_contract'])
    catalog = sdk.catalog(workspace_id)
    batch = read_batch(catalog, input['batch'], input)
    reference = batch['case_release']
    package = read_file(catalog, reference, PACKAGE_LIMIT)
    with TemporaryDirectory(prefix='j2-native-') as temporary:
        directory = Path(temporary)
        source = directory / 'source'
        source.mkdir()
        release = unpack_release(package, reference, source)
        config = {'schema_version': input['config']['schema_version'], 'execution': input['config']['execution'],
                  'cases': input['config']['cases'], 'target': batch['target']}
        case_id = config['cases'][0]
        case = release['cases'].get(case_id)
        if not case or case['definition_sha256'] != release['files'].get(f'cases/journey-2/{case_id}/case.json'):
            raise ValueError('case_not_in_release')
        required = required_sandbox_seconds(case['timeout_seconds'])
        if type(input['sandbox_timeout_seconds']) is not int or input['sandbox_timeout_seconds'] < required:
            raise ValueError('native_sandbox_budget_too_small')
        if type(input['report_volume_id']) is not int or input['report_volume_id'] <= 0:
            raise ValueError('native_report_volume_required')
        values = credential_values(catalog, input['credentials'], config)
        request = {'config': config, 'suite_id': batch['suite_id'], 'target_version': batch['target_version'],
                   'case_release': reference, 'case_definition_sha256': case['definition_sha256'], 'batch': input['batch']}
        (directory / 'request.json').write_text(json.dumps(request))
        env = {k: os.environ[k] for k in SYSTEM_ENV if k in os.environ}
        env.update(values, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1')
        env[JOURNAL_ENV] = str(directory / 'processes.jsonl')
        stage = run_process([str(python), '-m', 'journey.native_worker', '--request', str(directory / 'request.json')],
                            directory, env, required - 180)
        result_path = directory / 'native-result.json'
        result = json.loads(result_path.read_text()) if result_path.is_file() else {
            'state': 'needs_attention', 'summary': {'verdict': 'error', 'checkpoint_score': None,
            'harness_errors': [{'stage': 'native_worker', 'reason': 'case_receipt_missing'}]}}
        result.update(suite_id=batch['suite_id'], batch=input['batch'], case_id=case_id, host_workspace_id=workspace_id,
                      target=config['target'], case_release=reference, case_definition_sha256=case['definition_sha256'],
                      runtime_contract=input['runtime_contract'], runtime_source_commit=runtime['source_commit'], process=stage)
        if stage['timed_out'] or stage['exit_code'] != 0:
            result['state'] = 'needs_attention'
        try:
            payload = (directory / 'case-evidence.zip').read_bytes()
            if len(payload) > PACKAGE_LIMIT:
                raise ValueError('native_archive_too_large')
            with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
                for name in bundle.namelist():
                    data = bundle.read(name)
                    if any(value.encode() in data for value in values.values()):
                        raise ValueError('native_archive_contains_credentials')
            result['archive'] = put_archive(catalog, input['report_volume_id'],
                                           f"j2-{batch['suite_id']}-{case_id}.zip", payload)
        except Exception as error:
            result.update(state='needs_attention', archive_error=type(error).__name__)
        return redact(result, values.values())
