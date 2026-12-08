import faulthandler
import logging
import time

from codebuddy_proxy.__main__ import ObservedTimedRotatingFileHandler
from codebuddy_proxy import process_diagnostics


def _logger(path, *, max_bytes=12, backups=30):
    handler = ObservedTimedRotatingFileHandler(
        path, when='midnight', interval=1, backupCount=backups,
        encoding='utf-8', max_bytes=max_bytes,
    )
    handler.setFormatter(logging.Formatter('%(message)s'))
    logger = logging.Logger('rotation-test')
    logger.addHandler(handler)
    return logger, handler


def test_size_rotation_preserves_records_and_counts_legacy_files(tmp_path):
    path = tmp_path / 'proxy.log'
    (tmp_path / 'proxy.log.2000-01-01').write_text('old', encoding='utf-8')
    logger, handler = _logger(path, backups=3)
    try:
        for number in range(6):
            logger.info('记录%02d', number)
    finally:
        handler.close()
    files = sorted(tmp_path.glob('proxy.log.*'))
    assert len(files) == 3
    assert not (tmp_path / 'proxy.log.2000-01-01').exists()
    contents = [p.read_text(encoding='utf-8').strip() for p in files]
    contents.append(path.read_text(encoding='utf-8').strip())
    assert contents == [f'记录{i:02d}' for i in range(2, 6)]


def test_daily_rotation_and_oversize_record_remains_intact(tmp_path):
    path = tmp_path / 'proxy.log'
    logger, handler = _logger(path, max_bytes=12)
    try:
        logger.info('first')
        handler.rolloverAt = int(time.time()) - 1
        logger.info('next')
        logger.info('longer-than-limit')
    finally:
        handler.close()
    contents = [p.read_text(encoding='utf-8').strip() for p in tmp_path.glob('proxy.log.*')]
    assert sorted(contents) == ['first', 'next']
    assert path.read_text(encoding='utf-8') == 'longer-than-limit\n'


def test_crash_log_rotates_before_faulthandler_and_keeps_live_descriptor(tmp_path, monkeypatch):
    path = tmp_path / 'crash.log'
    path.write_text('existing crash', encoding='utf-8')
    original = process_diagnostics._rotate_crash_log
    monkeypatch.setattr(process_diagnostics, '_rotate_crash_log',
                        lambda path: original(path, max_bytes=1, backups=2))
    with process_diagnostics.ProcessDiagnostics(tmp_path) as monitor:
        assert (tmp_path / 'crash.log.1').read_text(encoding='utf-8') == 'existing crash'
        faulthandler.dump_traceback(file=monitor.crash_file, all_threads=False)
        monitor.crash_file.flush()
    assert 'most recent call first' in path.read_text(encoding='utf-8').lower()


def test_crash_log_backups_are_bounded(tmp_path):
    path = tmp_path / 'crash.log'
    for i in range(5):
        path.write_text(str(i), encoding='utf-8')
        process_diagnostics._rotate_crash_log(path, max_bytes=1, backups=2)
    assert (tmp_path / 'crash.log.1').read_text() == '4'
    assert (tmp_path / 'crash.log.2').read_text() == '3'
    assert not (tmp_path / 'crash.log.3').exists()


def test_failed_crash_rotation_does_not_disable_faulthandler(tmp_path, monkeypatch):
    def fail(path):
        raise OSError('private details')
    monkeypatch.setattr(process_diagnostics, '_rotate_crash_log', fail)
    with process_diagnostics.ProcessDiagnostics(tmp_path) as monitor:
        assert monitor.crash_file is not None and faulthandler.is_enabled()
    journal = (tmp_path / 'process-events.jsonl').read_text(encoding='utf-8')
    assert 'crash_log_rotation' in journal
    assert 'private details' not in journal
