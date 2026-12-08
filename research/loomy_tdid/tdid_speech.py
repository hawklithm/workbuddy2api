"""Observed speech-voice portion of the TDID device fingerprint."""


def speech_environment_expression() -> str:
    """Collect voice metadata from the current browser without sending it."""
    return ("(()=>{try{const s=window.speechSynthesis;"
            "if(!s||typeof s.getVoices!=='function')return null;"
            "return {voices:Array.from(s.getVoices(),v=>({name:v.name,lang:v.lang,"
            "localService:v.localService,default:v.default})),"
            "language:navigator.language,locale:new Intl.DateTimeFormat().resolvedOptions().locale}"
            "}catch{return null}})()")


def observed_speech_field(environment: dict) -> str:
    """Build field 4007 for the observed voice-object shapes."""
    if not isinstance(environment, dict) or not isinstance(environment.get('voices'), list):
        raise ValueError('invalid speech environment')
    if not all(isinstance(environment.get(k), str) for k in ('language', 'locale')):
        raise ValueError('invalid speech language')
    voices = environment['voices']
    for voice in voices:
        if (not isinstance(voice, dict) or not all(isinstance(voice.get(k), str) for k in ('name', 'lang'))
                or not all(type(voice.get(k)) is bool for k in ('localService', 'default'))):
            raise ValueError('unsupported voice entry')
    defaults = [voice for voice in voices if voice['default']]
    google = [voice for voice in voices if voice['name'].startswith('Google')]
    values = (len(voices), len({voice['lang'] for voice in voices}),
              sum(voice['localService'] for voice in voices), len(defaults),
              environment['language'], environment['locale'],
              defaults[0]['lang'] if len(defaults) == 1 else '', len(google),
              sum(voice['name'][6:7] == ' ' for voice in google),
              sum(voice['name'][6:7] == '\u00a0' for voice in google))
    return ','.join(map(str, values))
