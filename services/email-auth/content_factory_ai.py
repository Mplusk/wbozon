"""Owner-selected models and the read-only contract used by the n8n workflow."""
import hashlib
import hmac
import json
import re

_MODELS = 'content_factory_ai_models'
SELECTION_PATH = '/api/content-factory/selected-models'
_READER_DIRECTORY = '/etc/3dprinta-model-reader'


class UnsupportedSelection(ValueError):
    def __init__(self, field):
        self.field = field
        super().__init__('Unsupported ' + field + ' model')


def authenticate_reader(header):
    from content_factory_catalog_endpoint import read_service_digest
    if not isinstance(header, str) or not re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', header):
        return False
    try:
        digest = read_service_digest(_READER_DIRECTORY + '/token.sha256', ('/etc', _READER_DIRECTORY))
    except (OSError, ValueError, AttributeError):
        return False
    supplied = hashlib.sha256(header[7:].encode('ascii')).hexdigest().encode('ascii')
    return hmac.compare_digest(supplied, digest)


def _looks_like_secret(value):
    # Legacy identifiers may contain an embedded provider credential prefix.
    return bool(re.search(r'sk-|AIza', value, re.IGNORECASE))


def supported_model(field, value):
    if not isinstance(value, str) or len(value) > 80 or _looks_like_secret(value):
        return False
    if field == 'text':
        return bool(re.fullmatch(r'(?:gpt-[a-z0-9]|o[1-9])[a-z0-9._-]*', value)) and not any(
            word in value for word in ('image', 'audio', 'realtime', 'transcribe', 'tts', 'embedding', 'moderation'))
    if field == 'image':
        return bool(re.fullmatch(
            r'gpt-image-[a-z0-9][a-z0-9._-]*|models/(?:gemini-[a-z0-9._-]*image[a-z0-9._-]*|nano-banana[a-z0-9._-]*)',
            value))
    if field == 'video':
        return bool(re.fullmatch(r'(?:models/)?gemini-omni-[a-z0-9][a-z0-9._-]*', value))
    return False


def selected_models(vault):
    """Read all fields in one snapshot, including settings saved before rollout."""
    record = vault.read(_MODELS)
    models = {'text': None, 'image': None, 'video': None}
    if record is not None:
        if not isinstance(record, dict):
            raise ValueError('Invalid model selection')
        for field in models:
            value = record.get(field + '_model')
            if field == 'video' and value in ('', None):
                continue
            if not supported_model(field, value):
                raise UnsupportedSelection(field)
            models[field] = value.removeprefix('models/') if field == 'video' else value
    encoded = json.dumps(models, separators=(',', ':'), sort_keys=True).encode('ascii')
    return {'revision': hashlib.sha256(encoded).hexdigest(), 'models': models}


def save_models(vault, text_model, image_model, video_model):
    for field, value in (('text', text_model), ('image', image_model), ('video', video_model)):
        if not (field == 'video' and value == '') and not supported_model(field, value):
            raise UnsupportedSelection(field)
    vault.save(_MODELS, {'text_model': text_model, 'image_model': image_model, 'video_model': video_model})


def snapshot(vault):
    values = vault.read(_MODELS) or {}
    if not isinstance(values, dict):
        raise ValueError('Invalid stored settings')
    models = {name: values.get(name, '') for name in ('text_model', 'image_model', 'video_model')}
    # Invalid or legacy data is not reflected into HTML.
    if any(not isinstance(v, str) or len(v) > 80 or not re.fullmatch(r'[A-Za-z0-9._/-]*', v) or _looks_like_secret(v) for v in models.values()):
        raise ValueError('Invalid stored settings')
    return {'ai_settings': models}
