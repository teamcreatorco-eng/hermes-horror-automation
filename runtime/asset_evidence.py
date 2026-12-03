"""Check original file provenance; image appearance is decided in the scene gallery."""
import re
from pathlib import Path
from studio import core as c
from runtime.media_files import validate_image_download
from runtime.operation_store import save


def verify_asset(file: Path, expected: dict, observed: dict) -> dict:
    errors=[]; digest=None; dimensions=None
    try:
        validate_image_download(file); digest=c.digest(file)
        streams=[s for s in c.probe(file)['streams'] if s['codec_type']=='video']
        if len(streams)!=1: errors.append('Expected one decoded still image stream.')
        else: dimensions=[streams[0].get('width'),streams[0].get('height')]
    except (OSError,ValueError,KeyError): errors.append('Original image could not be decoded; HTML/login pages are not assets.')
    if dimensions is None or dimensions!=observed.get('dimensions') or not all(type(x) is int and x>0 for x in dimensions):
        errors.append('Decoded dimensions must match the observed original.')
    if observed.get('download')!={'method':'browser-original','confirmed':True}:
        errors.append('A confirmed original browser download is required; screenshots are diagnostics only.')
    for key in ('provider_project_id','provider_media_id'):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',str(observed.get(key,''))): errors.append('Missing or unsafe provider identity.')
    for key in ('provider_project_id','provider_media_id','submission_receipt'):
        if key in expected and observed.get(key)!=expected[key]:errors.append('Provider project, submission or selected output does not match the bound job.')
    if observed.get('prompt_sha256')!=expected.get('prompt_sha256') or observed.get('dependencies')!=expected.get('dependencies'):
        errors.append('Prompt or reference hashes do not match this asset.')
    # Older evidence stored this technical binding inside inspection. Accept it
    # for compatibility, but never require/consume image-quality judgements.
    legacy=observed.get('inspection') or {}
    file_digest=observed.get('file_sha256',legacy.get('sha256'))
    asset_id=observed.get('asset_id',legacy.get('asset_id'))
    if not digest or file_digest!=digest or asset_id!=expected.get('asset_id'):
        errors.append('Missing or stale downloaded-file digest/asset binding.')
    provenance={'status':'verified-original' if not errors else 'unverified','sha256':digest,
                'provider_project_id':observed.get('provider_project_id') if not errors else None,
                'provider_media_id':observed.get('provider_media_id') if not errors else None,
                'submission_receipt':observed.get('submission_receipt') if not errors else None,
                'prompt_sha256':expected.get('prompt_sha256'),'dependencies':expected.get('dependencies'),
                'dimensions':dimensions,'visual_review':'not_performed',
                'inspection_basis':'technical download/file/job binding only; user decides appearance in scene gallery'}
    return {'ready':not errors,'errors':errors,'sha256':digest,'provenance':provenance}


def registered_asset_ready(path, key, plan, state, compiled):
    """Technical dependency readiness, never a judgement of picture appearance."""
    item=state.get('assets',{}).get(key,{})
    proof=item.get('provenance',{})
    packet=compiled.get('images',{}).get(key,{})
    status=proof.get('status')
    valid_status=(status in ('verified-original','verified-reference')) if key.startswith(('CHAR-','BG-')) else (status=='verified-original')
    if (not valid_status or item.get('plan_sha256')!=c.plan_hash(plan)
            or not re.fullmatch(r'[0-9a-f]{64}',str(item.get('sha256','')))
            or proof.get('sha256')!=item.get('sha256') or not item.get('provider_asset_id')
            or item.get('provider_asset_id')!=proof.get('provider_media_id')
            or not proof.get('provider_project_id') or not proof.get('submission_receipt')
            or proof.get('prompt_sha256')!=c.plan_hash(packet)):
        return False
    dependencies={ref:state.get('assets',{}).get(ref,{}).get('sha256') for ref in packet.get('references',[])}
    if proof.get('dependencies')!=dependencies:return False
    if status=='verified-reference':
        return True
    try:c.checked_file(path,item)
    except (ValueError,KeyError,OSError):return False
    return True


def instruction_status(source: Path, installed: Path) -> dict:
    source_hash=c.digest(source) if source.is_file() else None
    installed_hash=c.digest(installed) if installed.is_file() else None
    return {'source_sha256':source_hash,'installed_sha256':installed_hash,
            'status':'missing' if not source_hash or not installed_hash else 'matching' if source_hash==installed_hash else 'drifted'}


def write_instruction_manifest(source: Path, installed: Path, output: Path) -> dict:
    result=instruction_status(source,installed)
    save(output,{'schema':'adaptive.v1',**result})
    return result
