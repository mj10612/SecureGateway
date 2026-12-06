"""Bounded, session-isolated CLI masking explanations (#390)."""
import json

from click.testing import CliRunner

from secure_gateway.cli import main


def test_explain_returns_aligned_spans_without_original_values():
    text = 'The SyntheticSecret and SyntheticSecret.'
    result = CliRunner().invoke(main, ['mask', text, '--language', 'en', '--sensitive-term', 'SyntheticSecret', '--explain', '--json-output'])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert 'SyntheticSecret' not in result.output
    assert body['uncertain'] is False
    assert body['stats']['replacement_count'] == 2
    assert body['stats']['unique_alias_count'] == 1
    assert body['policy']['forced_rule_count'] == 1
    assert body['policy']['selected_language'] == 'en'
    for span in body['spans']:
        assert text[span['original_start']:span['original_end']] == 'SyntheticSecret'
        assert body['masked'][span['masked_start']:span['masked_end']] == span['alias']
        assert not {'original', 'original_text', 'reason'} & span.keys()


def test_explain_without_json_flag_is_still_machine_readable():
    result = CliRunner().invoke(main, ['mask', '', '--explain'])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body['masked'] == '' and body['spans'] == []
    assert body['stats']['replacement_count'] == 0


def test_explain_rejects_input_above_preview_limit():
    result = CliRunner().invoke(main, ['mask', '가' * 90000, '--explain'])
    assert result.exit_code != 0
    assert '가' not in result.output


def test_explain_never_reads_or_writes_encrypted_session(tmp_path):
    target = tmp_path / 'session.enc'
    target.write_bytes(b'unchanged')
    result = CliRunner().invoke(main, ['mask', 'sample', '--explain', '--session-file', str(target)])
    assert result.exit_code != 0
    assert target.read_bytes() == b'unchanged'


def test_explain_file_and_stdin_are_equivalent(tmp_path):
    path = tmp_path / 'input.txt'
    text = 'The SyntheticSecret and SyntheticSecret.'
    path.write_text(text, encoding='utf-8')
    flags = ['--sensitive-term', 'SyntheticSecret', '--language', 'en', '--explain']
    runner = CliRunner()
    from_file = runner.invoke(main, ['mask', '--input-file', str(path), *flags])
    from_stdin = runner.invoke(main, ['mask', *flags], input=text)
    assert from_file.exit_code == from_stdin.exit_code == 0
    a, b = json.loads(from_file.output), json.loads(from_stdin.output)
    a['stats'].pop('duration_ms')
    b['stats'].pop('duration_ms')
    assert a == b


def test_explain_does_not_modify_existing_session():
    from secure_gateway.server import vault

    sid = 'explain-isolation-fixture'
    runner = CliRunner()
    try:
        normal = runner.invoke(main, ['mask', 'SyntheticOriginal', '--session-id', sid, '--json-output'])
        assert normal.exit_code == 0
        session = vault.get_session(sid)
        before = list(session.forward_store.items())
        result = runner.invoke(main, ['mask', 'SyntheticOther', '--session-id', sid, '--explain'])
        assert result.exit_code == 0
        assert list(session.forward_store.items()) == before
        assert vault.get_session(sid) is session
    finally:
        vault.clear_session(sid)


def test_explain_reports_uncertainty_without_fabricated_spans(monkeypatch):
    from secure_gateway import mask_explanation

    monkeypatch.setattr(mask_explanation, 'derive_spans', lambda *a, **kw: (True, []))
    result = CliRunner().invoke(main, ['mask', 'sample', '--explain'])
    assert result.exit_code == 0
    body = json.loads(result.output)
    assert body['uncertain'] is True and body['spans'] == []


def test_explain_deadline_error_contains_no_source(monkeypatch):
    from secure_gateway import mask_explanation

    monkeypatch.setattr(mask_explanation, 'EXPLAIN_SECONDS', -1)
    result = CliRunner().invoke(main, ['mask', 'SyntheticSecret', '--explain'])
    assert result.exit_code != 0
    assert 'deadline' in result.output.lower()
    assert 'SyntheticSecret' not in result.output


def test_explain_code_options_and_sensitive_numbers():
    result = CliRunner().invoke(main, ['mask', 'secret_total = 123', '--mode', 'code_aware',
                                      '--code-language', 'python', '--mask-numbers', '--explain'])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert 'secret_total' not in result.output
    assert '123' not in body['masked']
    assert body['policy']['code_language'] == 'python'
    assert body['policy']['domain_policy_version'] is None


def test_explain_matches_normal_cli_masking_output():
    from secure_gateway.server import vault

    sid = 'explain-equivalence-fixture'
    text = 'The SyntheticSecret and SyntheticSecret.'
    flags = ['--language', 'en', '--sensitive-term', 'SyntheticSecret', '--json-output']
    runner = CliRunner()
    try:
        normal = runner.invoke(main, ['mask', text, '--session-id', sid, *flags])
        explained = runner.invoke(main, ['mask', text, *flags, '--explain'])
        assert normal.exit_code == explained.exit_code == 0
        assert json.loads(normal.output)['masked_text'] == json.loads(explained.output)['masked']
    finally:
        vault.clear_session(sid)


def test_explain_sanitizes_engine_errors(monkeypatch):
    from secure_gateway import mask_explanation

    def fail(*args, **kwargs):
        raise ValueError('SyntheticPrivateFailure')

    monkeypatch.setattr(mask_explanation.MaskingEngine, 'mask_text', fail)
    result = CliRunner().invoke(main, ['mask', 'SyntheticSecret', '--explain'])
    assert result.exit_code != 0
    assert 'SyntheticSecret' not in result.output and 'SyntheticPrivateFailure' not in result.output


def test_explain_rejects_oversized_utf8_file(tmp_path):
    path = tmp_path / 'oversized.txt'
    path.write_bytes(b'x' * (256 * 1024 + 1))
    result = CliRunner().invoke(main, ['mask', '--input-file', str(path), '--explain'])
    assert result.exit_code != 0
    assert 'Input size limit' in result.output
